#!/usr/bin/env python3
"""Python parity test for typemappingtestlib.

Drives the generated Python wrapper API of the FFI library. The
`TYPEMAP_BUILD_DIR` env var selects the build subdirectory (defaults
to `build`, matching `nimble runTypeMapTestLibPy`).

The wrapper exposes:
    class Typemappingtestlib:
        def create_context() -> Result[None]
        def valid_context() -> bool
        def __bool__() -> bool
        def shutdown() -> None
        ctx -> int                    (property)
    Result[T]: .is_ok() / .is_err() / .value / .error / bool(r)
    Priority(IntEnum): pLow / pMedium / pHigh / pCritical

Per-request methods return Result[<TypeName>]; per-event methods follow
on_<name>(callback) -> int  /  off_<name>(handle = 0) -> None where the
callback receives (lib_instance, *unpacked_payload_fields).
"""

from __future__ import annotations

import os
import sys
import threading
import time
import unittest
from pathlib import Path

_BUILD_DIR_NAME = os.environ.get("TYPEMAP_BUILD_DIR", "build")
_HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(_HERE / _BUILD_DIR_NAME))

from typemappingtestlib import (  # noqa: E402
    Inner,
    Priority,
    Result,
    Slot,
    Tag,
    Typemappingtestlib,
)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _wait_for(predicate, timeout: float = 2.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    return predicate()


def _make_lib() -> Typemappingtestlib:
    """Construct + create_context, asserting success."""
    lib = Typemappingtestlib()
    init = lib.create_context()
    assert init.is_ok(), f"create_context failed: {init.error}"
    return lib


# ---------------------------------------------------------------------------
# Lifecycle
# ---------------------------------------------------------------------------


class TestLifecycle(unittest.TestCase):
    def test_create_and_shutdown(self):
        lib = Typemappingtestlib()
        self.assertFalse(lib)
        self.assertEqual(lib.ctx, 0)
        r = lib.create_context()
        self.assertTrue(r.is_ok(), r.error)
        self.assertTrue(lib)
        self.assertNotEqual(lib.ctx, 0)
        lib.shutdown()
        self.assertFalse(lib)

    def test_context_manager(self):
        with Typemappingtestlib() as lib:
            self.assertTrue(lib.create_context().is_ok())
            self.assertTrue(lib)
        self.assertFalse(lib)

    def test_double_shutdown_is_safe(self):
        lib = _make_lib()
        lib.shutdown()
        lib.shutdown()  # second call is a no-op

    def test_shutdown_from_own_callback_keeps_context(self):
        # The library refuses _shutdown on the context's own delivery thread
        # (-2); the wrapper must keep the context so a later shutdown() from
        # this thread still tears it down.
        lib = _make_lib()
        ctx = lib.ctx
        ev = threading.Event()
        after = []

        def cb(owner):
            owner.shutdown()
            after.append(owner.ctx)
            ev.set()

        lib.on_void_ping(cb)
        lib.void_action_request("trigger")  # provider emits VoidPing
        self.assertTrue(ev.wait(2.0))
        self.assertEqual(after, [ctx])  # refused: ctx kept
        self.assertTrue(lib)
        self.assertTrue(lib.echo_request("still alive").is_ok())
        lib.shutdown()
        self.assertFalse(lib)

    def test_double_create_returns_err(self):
        lib = _make_lib()
        try:
            r = lib.create_context()
            self.assertTrue(r.is_err())
            self.assertIn("already", r.error.lower())
        finally:
            lib.shutdown()

    def test_request_without_context_returns_err(self):
        lib = Typemappingtestlib()
        try:
            r = lib.echo_request("hi")
            self.assertTrue(r.is_err())
        finally:
            lib.shutdown()


# ---------------------------------------------------------------------------
# Requests
# ---------------------------------------------------------------------------


class TestRequests(unittest.TestCase):
    def setUp(self):
        self.lib = _make_lib()

    def tearDown(self):
        self.lib.shutdown()

    def test_initialize_request(self):
        r = self.lib.initialize_request("ctx-A")
        self.assertTrue(r.is_ok(), r.error)
        self.assertEqual(r.value.label, "ctx-A")

    def test_echo_request(self):
        self.lib.initialize_request("ctx-A")
        r = self.lib.echo_request("hello")
        self.assertTrue(r.is_ok(), r.error)
        self.assertEqual(r.value.reply, "ctx-A:hello")

    def test_counter_increments(self):
        for expected in range(1, 4):
            r = self.lib.counter_request()
            self.assertTrue(r.is_ok())
            self.assertEqual(r.value.value, expected)

    def test_multiple_echo(self):
        self.lib.initialize_request("multi")
        for i in range(5):
            r = self.lib.echo_request(f"m-{i}")
            self.assertTrue(r.is_ok())
            self.assertEqual(r.value.reply, f"multi:m-{i}")

    def test_dual_sig_zero(self):
        r = self.lib.dual_sig_request_zero()
        self.assertTrue(r.is_ok(), r.error)
        self.assertEqual(r.value.label, "zero")
        self.assertEqual(r.value.counter, 0)

    def test_dual_sig_with_label(self):
        r = self.lib.dual_sig_request_with_label("hello", 7)
        self.assertTrue(r.is_ok(), r.error)
        self.assertEqual(r.value.label, "hello")
        self.assertEqual(r.value.counter, 7)


# ---------------------------------------------------------------------------
# Primitive (non-object) broker types
# ---------------------------------------------------------------------------


class TestPrimitiveBrokerTypes(unittest.TestCase):
    """IntResultRequest = int32 and SimpleIntEvent = int64 — broker types
    that are bare primitives rather than objects. The wrapper exposes
    `IntResultRequest` as the underlying `int` alias and SimpleIntEvent
    delivers the payload as a bare scalar to the callback."""

    def setUp(self):
        self.lib = _make_lib()

    def tearDown(self):
        self.lib.shutdown()

    def test_int_result_request(self):
        r = self.lib.int_result_request(21)
        self.assertTrue(r.is_ok(), r.error)
        # `IntResultRequest` is a `distinct int32` alias, exposed by the
        # Python wrapper as the bare `int` itself rather than a wrapper
        # dataclass.
        self.assertEqual(r.value, 42)  # provider returns value * 2

    def test_signals(self):
        # One-way signals (slot-free _call): object payload + scalar payload.
        # Fire both, then read the recorded state back to verify delivery.
        self.lib.ingest_signal(1, "hello", [10, 20, 30])
        self.lib.scalar_signal(42)
        time.sleep(0.05)
        r = self.lib.last_signal_state()
        self.assertTrue(r.is_ok(), r.error)
        st = r.value
        self.assertEqual(st.id, 1)
        self.assertEqual(st.label, "hello")
        self.assertEqual(st.valueCount, 3)
        self.assertEqual(st.valueSum, 60)
        self.assertEqual(st.scalarVal, 42)
        self.assertEqual(st.objCount, 1)
        self.assertEqual(st.scalarCount, 1)

    def test_simple_int_event(self):
        received = []
        ev = threading.Event()

        def cb(_lib, value):
            received.append(value)
            ev.set()

        h = self.lib.on_simple_int_event(cb)
        self.assertNotEqual(h, 0)
        self.lib.int_result_request(5)  # provider emits SimpleIntEvent(value * 10)
        self.assertTrue(ev.wait(1.0))
        self.assertEqual(received, [50])
        self.lib.off_simple_int_event(h)


# ---------------------------------------------------------------------------
# Void (payload-less) broker types
# ---------------------------------------------------------------------------


class TestVoidBrokerTypes(unittest.TestCase):
    """VoidActionRequest (`type X = void`) and VoidPing (a `void` event).
    The request carries only an ok/err signal; the event callback receives
    no payload argument."""

    def setUp(self):
        self.lib = _make_lib()

    def tearDown(self):
        self.lib.shutdown()

    def test_void_action_request(self):
        ok = self.lib.void_action_request("go")
        self.assertTrue(ok.is_ok(), ok.error)

        bad = self.lib.void_action_request("")  # provider rejects empty label
        self.assertTrue(bad.is_err())

    def test_void_ping_event(self):
        received = []
        ev = threading.Event()

        def cb(_lib):
            received.append(1)
            ev.set()

        h = self.lib.on_void_ping(cb)
        self.assertNotEqual(h, 0)

        self.lib.void_action_request("trigger")  # provider emits VoidPing
        self.assertTrue(ev.wait(1.0))
        self.assertEqual(received, [1])

        self.lib.off_void_ping(h)


# ---------------------------------------------------------------------------
# Scalar types
# ---------------------------------------------------------------------------


class TestScalarTypes(unittest.TestCase):
    def setUp(self):
        self.lib = _make_lib()

    def tearDown(self):
        self.lib.shutdown()

    def test_bool_true(self):
        r = self.lib.prim_scalar_request(True, 1, 2, 3.5)
        self.assertTrue(r.is_ok())
        self.assertTrue(r.value.flag)

    def test_bool_false(self):
        r = self.lib.prim_scalar_request(False, 0, 0, 0.0)
        self.assertTrue(r.is_ok())
        self.assertFalse(r.value.flag)

    def test_int32_roundtrip(self):
        for v in (-(2**31), 0, 2**31 - 1):
            r = self.lib.prim_scalar_request(False, v, 0, 0.0)
            self.assertTrue(r.is_ok())
            self.assertEqual(r.value.i32, v)

    def test_int64_roundtrip(self):
        for v in (-(2**63), 0, 2**63 - 1, -9_000_000_000_000):
            r = self.lib.prim_scalar_request(False, 0, v, 0.0)
            self.assertTrue(r.is_ok())
            self.assertEqual(r.value.i64, v)

    def test_float64_pi_bits(self):
        pi = 3.141592653589793
        r = self.lib.prim_scalar_request(False, 0, 0, pi)
        self.assertTrue(r.is_ok())
        self.assertAlmostEqual(r.value.f64, pi, places=15)


# ---------------------------------------------------------------------------
# Enum + distinct
# ---------------------------------------------------------------------------


class TestEnumDistinct(unittest.TestCase):
    def setUp(self):
        self.lib = _make_lib()

    def tearDown(self):
        self.lib.shutdown()

    def test_all_priority_values(self):
        for p in (Priority.pLow, Priority.pMedium, Priority.pHigh, Priority.pCritical):
            r = self.lib.typed_scalar_request(p, 1)
            self.assertTrue(r.is_ok())
            self.assertEqual(r.value.priority, p)

    def test_jobid_zero(self):
        r = self.lib.typed_scalar_request(Priority.pMedium, 0)
        self.assertTrue(r.is_ok())
        self.assertEqual(r.value.jobId, 0)
        self.assertEqual(r.value.nextId, 1)

    def test_jobid_max_minus_one(self):
        # rt.jobid_big.nextId — INT32_MAX-1 wraps to INT32_MAX, no overflow
        r = self.lib.typed_scalar_request(Priority.pLow, 2**31 - 2)
        self.assertTrue(r.is_ok())
        self.assertEqual(r.value.jobId, 2**31 - 2)
        self.assertEqual(r.value.nextId, 2**31 - 1)


# ---------------------------------------------------------------------------
# Container types — request results
# ---------------------------------------------------------------------------


class TestSeqByte(unittest.TestCase):
    def setUp(self):
        self.lib = _make_lib()

    def tearDown(self):
        self.lib.shutdown()

    def test_empty(self):
        r = self.lib.byte_seq_request(0)
        self.assertTrue(r.is_ok())
        self.assertEqual(list(r.value.data), [])

    def test_length(self):
        r = self.lib.byte_seq_request(5)
        self.assertTrue(r.is_ok())
        self.assertEqual(list(r.value.data), [0, 1, 2, 3, 4])

    def test_wrap_around(self):
        r = self.lib.byte_seq_request(260)
        self.assertTrue(r.is_ok())
        data = list(r.value.data)
        self.assertEqual(len(data), 260)
        self.assertEqual(data[0], 0)
        self.assertEqual(data[255], 255)
        self.assertEqual(data[256], 0)

    def test_large(self):
        # rt.byte_seq_large — exercises CBOR multi-byte length encoding
        r = self.lib.byte_seq_request(4096)
        self.assertTrue(r.is_ok())
        self.assertEqual(len(list(r.value.data)), 4096)


class TestSeqString(unittest.TestCase):
    def setUp(self):
        self.lib = _make_lib()

    def tearDown(self):
        self.lib.shutdown()

    def test_empty_result(self):
        r = self.lib.string_seq_request("x", 0)
        self.assertTrue(r.is_ok())
        self.assertEqual(list(r.value.items), [])

    def test_count(self):
        r = self.lib.string_seq_request("x", 3)
        self.assertTrue(r.is_ok())
        self.assertEqual(list(r.value.items), ["x-0", "x-1", "x-2"])

    def test_special_chars(self):
        r = self.lib.string_seq_request("a/b:c", 2)
        self.assertTrue(r.is_ok())
        self.assertEqual(list(r.value.items), ["a/b:c-0", "a/b:c-1"])

    def test_param_empty(self):
        r = self.lib.seq_string_param_request([])
        self.assertTrue(r.is_ok())
        self.assertEqual(r.value.count, 0)

    def test_param_unicode(self):
        r = self.lib.seq_string_param_request(["héllo", "wörld"])
        self.assertTrue(r.is_ok())
        self.assertEqual(r.value.count, 2)
        self.assertEqual(r.value.joined, "héllo,wörld")


class TestSeqPrim(unittest.TestCase):
    def setUp(self):
        self.lib = _make_lib()

    def tearDown(self):
        self.lib.shutdown()

    def test_empty(self):
        r = self.lib.prim_seq_request(0)
        self.assertTrue(r.is_ok())
        self.assertEqual(list(r.value.values), [])

    def test_values(self):
        r = self.lib.prim_seq_request(4)
        self.assertTrue(r.is_ok())
        self.assertEqual(list(r.value.values), [0, 10, 20, 30])

    def test_param_sum(self):
        r = self.lib.prim_seq_param_request([1, 2, 3, 4])
        self.assertTrue(r.is_ok())
        self.assertEqual(r.value.count, 4)
        self.assertEqual(r.value.total, 10)


class TestArrays(unittest.TestCase):
    def setUp(self):
        self.lib = _make_lib()

    def tearDown(self):
        self.lib.shutdown()

    def test_fixed_array(self):
        r = self.lib.fixed_array_request(5)
        self.assertTrue(r.is_ok())
        self.assertEqual(list(r.value.values), [5, 10, 15, 20])
        self.assertEqual(r.value.ts, 5)

    def test_fixed_array_zero(self):
        r = self.lib.fixed_array_request(0)
        self.assertTrue(r.is_ok())
        self.assertEqual(list(r.value.values), [0, 0, 0, 0])

    def test_fixed_array_negative(self):
        r = self.lib.fixed_array_request(-3)
        self.assertTrue(r.is_ok())
        self.assertEqual(list(r.value.values), [-3, -6, -9, -12])

    def test_const_array(self):
        r = self.lib.const_array_request(3)
        self.assertTrue(r.is_ok())
        self.assertEqual(list(r.value.values), [3, 6, 9, 12, 15, 18])

    def test_const_array_zero(self):
        r = self.lib.const_array_request(0)
        self.assertTrue(r.is_ok())
        self.assertEqual(list(r.value.values), [0] * 6)


class TestSeqObject(unittest.TestCase):
    def setUp(self):
        self.lib = _make_lib()

    def tearDown(self):
        self.lib.shutdown()

    def test_seq_tag_result(self):
        r = self.lib.obj_seq_result_request(2)
        self.assertTrue(r.is_ok())
        tags = list(r.value.tags)
        self.assertEqual(len(tags), 2)
        self.assertEqual(tags[0].key, "key-0")
        self.assertEqual(tags[1].value, "val-1")

    def test_seq_tag_empty(self):
        r = self.lib.obj_seq_result_request(0)
        self.assertTrue(r.is_ok())
        self.assertEqual(list(r.value.tags), [])

    def test_seq_tag_param(self):
        tags_in = [Tag(key="alpha", value="1"), Tag(key="beta", value="2")]
        r = self.lib.obj_seq_param_request(tags_in)
        self.assertTrue(r.is_ok())
        self.assertEqual(r.value.count, 2)
        self.assertEqual(r.value.first, "alpha")

    def test_obj_as_param(self):
        # Object-as-request-param — universally supported now that the
        # native ABI was retired (see doc/TYPESUPPORT.md §2).
        r = self.lib.obj_param_request(Tag(key="k", value="v"))
        self.assertTrue(r.is_ok())
        self.assertEqual(r.value.summary, "k=v")

    def test_opt_scalar_present(self):
        # Native + CBOR Option[int32] probe (Phase E1).
        r = self.lib.opt_scalar_request(True)
        self.assertTrue(r.is_ok())
        self.assertEqual(r.value.value, 42)

    def test_opt_scalar_absent(self):
        r = self.lib.opt_scalar_request(False)
        self.assertTrue(r.is_ok())
        self.assertIsNone(r.value.value)

    def test_opt_string_present(self):
        # Phase E2a — Option[string]. Native + CBOR.
        r = self.lib.opt_string_request(True)
        self.assertTrue(r.is_ok())
        self.assertEqual(r.value.value, "hello")

    def test_opt_string_absent(self):
        r = self.lib.opt_string_request(False)
        self.assertTrue(r.is_ok())
        self.assertIsNone(r.value.value)

    def test_opt_obj_present(self):
        # Phase E3 — Option[Tag]. Native + CBOR.
        r = self.lib.opt_obj_request(True)
        self.assertTrue(r.is_ok())
        self.assertIsNotNone(r.value.value)
        self.assertEqual(r.value.value.key, "ok")
        self.assertEqual(r.value.value.value, "yes")

    def test_opt_obj_absent(self):
        r = self.lib.opt_obj_request(False)
        self.assertTrue(r.is_ok())
        self.assertIsNone(r.value.value)

    # results' Opt[T] must be indistinguishable from Option[T] in the wrapper.
    def test_opt_wrap_scalar_present(self):
        r = self.lib.opt_wrap_scalar_request(True)
        self.assertTrue(r.is_ok())
        self.assertEqual(r.value.value, 42)

    def test_opt_wrap_scalar_absent(self):
        r = self.lib.opt_wrap_scalar_request(False)
        self.assertTrue(r.is_ok())
        self.assertIsNone(r.value.value)

    def test_opt_wrap_string_present(self):
        r = self.lib.opt_wrap_string_request(True)
        self.assertTrue(r.is_ok())
        self.assertEqual(r.value.value, "hello")

    def test_opt_wrap_string_absent(self):
        r = self.lib.opt_wrap_string_request(False)
        self.assertTrue(r.is_ok())
        self.assertIsNone(r.value.value)

    def test_opt_wrap_obj_present(self):
        r = self.lib.opt_wrap_obj_request(True)
        self.assertTrue(r.is_ok())
        self.assertIsNotNone(r.value.value)
        self.assertEqual(r.value.value.key, "ok")
        self.assertEqual(r.value.value.value, "yes")

    def test_opt_wrap_obj_absent(self):
        r = self.lib.opt_wrap_obj_request(False)
        self.assertTrue(r.is_ok())
        self.assertIsNone(r.value.value)

    def test_opt_seq_present(self):
        # Option[seq[byte]] — native E2b + CBOR.
        r = self.lib.opt_seq_request(True)
        self.assertTrue(r.is_ok())
        v = r.value.value
        self.assertIsNotNone(v)
        # CBOR wrapper maps `seq[byte]` (incl. nested in Option) to bytes;
        # native ctypes wrapper materialises into a list[int]. Both are
        # acceptable — assert content equivalence.
        self.assertEqual(bytes(v) if isinstance(v, list) else v, bytes([1, 2, 3, 4]))

    def test_opt_seq_absent(self):
        r = self.lib.opt_seq_request(False)
        self.assertTrue(r.is_ok())
        self.assertIsNone(r.value.value)

    def test_bytes_echo_request_roundtrip(self):
        # Inbound `seq[byte]` byte-string probe — cbor2 encodes Python
        # `bytes` as CBOR byte string (major type 2), which the Nim
        # provider expects.
        r = self.lib.bytes_echo_request(bytes([10, 20, 30, 40, 50]))
        self.assertTrue(r.is_ok())
        self.assertEqual(r.value.length, 5)
        self.assertEqual(r.value.first, 10)
        self.assertEqual(r.value.last, 50)

    def test_bytes_echo_request_empty(self):
        r = self.lib.bytes_echo_request(b"")
        self.assertTrue(r.is_ok())
        self.assertEqual(r.value.length, 0)
        self.assertEqual(r.value.first, -1)
        self.assertEqual(r.value.last, -1)

    def test_scan_request_forward(self):
        from typemappingtestlib import KeyRange
        kr = KeyRange(startKey="lo", stopKey="hi")
        r = self.lib.scan_request("scan", kr, False)
        self.assertTrue(r.is_ok())
        self.assertEqual(len(r.value.rows), 3)
        self.assertEqual(r.value.rows[0].key, "0:lo")
        self.assertEqual(r.value.rows[2].key, "2:lo")
        self.assertEqual(r.value.rows[0].payload, "scan-row-0:hi")

    def test_scan_request_reverse(self):
        from typemappingtestlib import KeyRange
        kr = KeyRange(startKey="lo", stopKey="hi")
        r = self.lib.scan_request("scan", kr, True)
        self.assertTrue(r.is_ok())
        self.assertEqual(len(r.value.rows), 3)
        self.assertEqual(r.value.rows[0].key, "2:lo")
        self.assertEqual(r.value.rows[2].key, "0:lo")


# ---------------------------------------------------------------------------
# Events
# ---------------------------------------------------------------------------


class TestEvents(unittest.TestCase):
    def setUp(self):
        self.lib = _make_lib()

    def tearDown(self):
        self.lib.shutdown()

    def test_counter_changed(self):
        received = []
        ev = threading.Event()

        def cb(_lib, value):
            received.append(value)
            ev.set()

        h = self.lib.on_counter_changed(cb)
        self.assertNotEqual(h, 0)
        self.lib.counter_request()
        self.assertTrue(ev.wait(1.0))
        self.assertEqual(received, [1])
        self.lib.off_counter_changed(h)

    def test_off_stops_delivery(self):
        count = [0]

        def cb(_lib, _value):
            count[0] += 1

        h = self.lib.on_counter_changed(cb)
        self.lib.counter_request()
        _wait_for(lambda: count[0] >= 1)
        self.lib.off_counter_changed(h)
        before = count[0]
        self.lib.counter_request()
        time.sleep(0.1)
        self.assertEqual(count[0], before)

    def test_prim_scalar_event(self):
        captured = {}
        ev = threading.Event()

        def cb(_lib, flag, i32, i64, f64):
            captured["flag"] = flag
            captured["i32"] = i32
            captured["i64"] = i64
            captured["f64"] = f64
            ev.set()

        h = self.lib.on_prim_scalar_event(cb)
        self.lib.prim_scalar_request(True, 7, 1234567890123, 3.5)
        self.assertTrue(ev.wait(1.0))
        self.assertEqual(captured["i64"], 1234567890123)
        self.assertEqual(captured["f64"], 3.5)
        self.lib.off_prim_scalar_event(h)

    def test_typed_scalar_event(self):
        captured = {}
        ev = threading.Event()

        def cb(_lib, priority, jobId, ts):
            captured["priority"] = priority
            captured["jobId"] = jobId
            captured["ts"] = ts
            ev.set()

        h = self.lib.on_typed_scalar_event(cb)
        self.lib.typed_scalar_request(Priority.pHigh, 41)
        self.assertTrue(ev.wait(1.0))
        self.assertEqual(captured["priority"], Priority.pHigh)
        self.assertEqual(captured["ts"], 410)
        self.lib.off_typed_scalar_event(h)

    def test_string_seq_event(self):
        captured = {}
        ev = threading.Event()

        def cb(_lib, items):
            captured["items"] = list(items)
            ev.set()

        h = self.lib.on_string_seq_event(cb)
        self.lib.string_seq_request("x", 3)
        self.assertTrue(ev.wait(1.0))
        self.assertEqual(captured["items"], ["x-0", "x-1", "x-2"])
        self.lib.off_string_seq_event(h)

    def test_fixed_array_event(self):
        captured = {}
        ev = threading.Event()

        def cb(_lib, values):
            captured["values"] = list(values)
            ev.set()

        h = self.lib.on_fixed_array_event(cb)
        self.lib.fixed_array_request(5)
        self.assertTrue(ev.wait(1.0))
        self.assertEqual(captured["values"], [5, 10, 15, 20])
        self.lib.off_fixed_array_event(h)

    def test_tag_seq_event(self):
        captured = []
        ev = threading.Event()

        def cb(_lib, tags):
            captured.extend((t.key, t.value) for t in tags)
            ev.set()

        h = self.lib.on_tag_seq_event(cb)
        self.lib.obj_seq_result_request(2)
        self.assertTrue(ev.wait(1.0))
        self.assertEqual(captured, [("key-0", "val-0"), ("key-1", "val-1")])
        self.lib.off_tag_seq_event(h)


# ---------------------------------------------------------------------------
# Multi-listener
# ---------------------------------------------------------------------------


class TestMultipleListeners(unittest.TestCase):
    def setUp(self):
        self.lib = _make_lib()

    def tearDown(self):
        self.lib.shutdown()

    def test_two_listeners_both_receive(self):
        s1, s2 = [], []
        l1 = threading.Lock()
        l2 = threading.Lock()

        def cb1(_lib, _value):
            with l1:
                s1.append(_value)

        def cb2(_lib, _value):
            with l2:
                s2.append(_value)

        h1 = self.lib.on_counter_changed(cb1)
        h2 = self.lib.on_counter_changed(cb2)
        self.lib.counter_request()
        _wait_for(lambda: len(s1) >= 1 and len(s2) >= 1)
        self.assertEqual(s1, [1])
        self.assertEqual(s2, [1])
        self.lib.off_counter_changed(h1)
        self.lib.off_counter_changed(h2)

    def test_remove_one_keeps_other(self):
        s1, s2 = [], []
        l1, l2 = threading.Lock(), threading.Lock()

        def cb1(_lib, v):
            with l1:
                s1.append(v)

        def cb2(_lib, v):
            with l2:
                s2.append(v)

        h1 = self.lib.on_counter_changed(cb1)
        h2 = self.lib.on_counter_changed(cb2)
        self.lib.counter_request()
        _wait_for(lambda: len(s1) >= 1 and len(s2) >= 1)
        self.lib.off_counter_changed(h1)
        self.lib.counter_request()
        _wait_for(lambda: len(s2) >= 2)
        time.sleep(0.05)
        self.assertEqual(len(s1), 1)
        self.assertEqual(len(s2), 2)
        self.lib.off_counter_changed(h2)


# ---------------------------------------------------------------------------
# Multi-context
# ---------------------------------------------------------------------------


class TestMultiContext(unittest.TestCase):
    def test_independent_counters(self):
        a = _make_lib()
        b = _make_lib()
        try:
            self.assertNotEqual(a.ctx, b.ctx)
            a.initialize_request("alpha")
            b.initialize_request("beta")
            for i in range(1, 4):
                self.assertEqual(a.counter_request().value.value, i)
            for i in range(1, 3):
                self.assertEqual(b.counter_request().value.value, i)
            self.assertEqual(a.counter_request().value.value, 4)
        finally:
            a.shutdown()
            b.shutdown()

    def test_independent_echo(self):
        a = _make_lib()
        b = _make_lib()
        try:
            a.initialize_request("one")
            b.initialize_request("two")
            self.assertEqual(a.echo_request("x").value.reply, "one:x")
            self.assertEqual(b.echo_request("x").value.reply, "two:x")
        finally:
            a.shutdown()
            b.shutdown()


# ---------------------------------------------------------------------------
# Foreign-thread stress (light) — exercise ctypes callback handoff
# ---------------------------------------------------------------------------


class TestForeignThreadStress(unittest.TestCase):
    def setUp(self):
        self.lib = _make_lib()
        self.lib.initialize_request("stress")

    def tearDown(self):
        self.lib.shutdown()

    def test_concurrent_echo(self):
        threads = 4
        iters = 10
        failures = []

        def run(t):
            for i in range(iters):
                r = self.lib.echo_request(f"t{t}-i{i}")
                if not r.is_ok() or not r.value.reply.startswith("stress:"):
                    failures.append(r.error or "bad reply")

        ts = [threading.Thread(target=run, args=(i,)) for i in range(threads)]
        for t in ts:
            t.start()
        for t in ts:
            t.join()
        self.assertEqual(failures, [])

    def test_concurrent_seq_object(self):
        threads = 4
        iters = 10
        failures = []

        def run(_):
            for _i in range(iters):
                r = self.lib.obj_seq_result_request(5)
                if not r.is_ok() or len(list(r.value.tags)) != 5:
                    failures.append("bad seq[Tag] count")

        ts = [threading.Thread(target=run, args=(i,)) for i in range(threads)]
        for t in ts:
            t.start()
        for t in ts:
            t.join()
        self.assertEqual(failures, [])


# ---------------------------------------------------------------------------
# Listener correctness — seq[object] callback memory safety
# ---------------------------------------------------------------------------


class TestSeqObjectEventMemorySafety(unittest.TestCase):
    def test_callback_data_correctness(self):
        lib = _make_lib()
        try:
            received = []
            lock = threading.Lock()

            def cb(_lib, tags):
                snap = [(t.key, t.value) for t in tags]
                with lock:
                    received.append(snap)

            h = lib.on_tag_seq_event(cb)
            self.assertNotEqual(h, 0)
            for n in (3, 5, 0):
                lib.obj_seq_result_request(n)
            _wait_for(lambda: len(received) >= 3)
            self.assertEqual(len(received), 3)
            self.assertEqual(len(received[0]), 3)
            self.assertEqual(received[0][0], ("key-0", "val-0"))
            self.assertEqual(len(received[1]), 5)
            self.assertEqual(received[1][4], ("key-4", "val-4"))
            self.assertEqual(received[2], [])
            lib.off_tag_seq_event(h)
        finally:
            lib.shutdown()

    def test_rapid_fire_no_leak(self):
        lib = _make_lib()
        try:
            count = [0]
            lock = threading.Lock()

            def cb(_lib, _tags):
                with lock:
                    count[0] += 1

            h = lib.on_tag_seq_event(cb)
            iterations = 50
            for _ in range(iterations):
                lib.obj_seq_result_request(10)
            _wait_for(lambda: count[0] >= iterations, timeout=10.0)
            self.assertEqual(count[0], iterations)
            lib.off_tag_seq_event(h)
        finally:
            lib.shutdown()


class TestPreviouslyRestrictedShapes(unittest.TestCase):
    """Shapes that TYPESUPPORT.md historically marked ❌/❓ before the
    native ABI was retired. The CBOR codec handles all of them
    uniformly; these tests lock the behaviour in."""

    def setUp(self):
        self.lib = _make_lib()

    def tearDown(self):
        self.lib.shutdown()

    # ----- seq[Object<seq>] -----

    def test_list_inners_result_empty(self):
        r = self.lib.list_inners_request(0)
        self.assertTrue(r.is_ok())
        self.assertEqual(list(r.value.items), [])

    def test_list_inners_result_count_and_fields(self):
        r = self.lib.list_inners_request(3)
        self.assertTrue(r.is_ok())
        items = list(r.value.items)
        self.assertEqual(len(items), 3)
        self.assertEqual(items[0].id, 0)
        self.assertEqual(items[0].tag, "inner-0")
        self.assertEqual(bytes(items[0].bytes), bytes([0]))
        self.assertEqual(items[2].id, 2)
        self.assertEqual(items[2].tag, "inner-2")
        self.assertEqual(bytes(items[2].bytes), bytes([2, 3, 4]))

    def test_bulk_inners_param_roundtrip(self):
        gen = self.lib.list_inners_request(5)
        self.assertTrue(gen.is_ok())
        r = self.lib.bulk_inners_request(list(gen.value.items))
        self.assertTrue(r.is_ok())
        self.assertEqual(r.value.idSum, 10)
        self.assertEqual(r.value.byteCount, 15)

    def test_inners_updated_event(self):
        received: list[list[Inner]] = []
        evt = threading.Event()

        def cb(_lib, items):
            received.append([
                Inner(id=it.id, tag=it.tag, bytes=bytes(it.bytes)) for it in items
            ])
            evt.set()

        h = self.lib.on_inners_updated_event(cb)
        self.lib.trigger_inners_updated_request(4)
        self.assertTrue(evt.wait(2.0))
        self.assertEqual(len(received), 1)
        snap = received[0]
        self.assertEqual(len(snap), 4)
        self.assertEqual(snap[0].id, 0)
        self.assertEqual(snap[0].tag, "evt-0")
        self.assertEqual(bytes(snap[0].bytes), bytes([0]))
        self.assertEqual(snap[3].id, 3)
        self.assertEqual(bytes(snap[3].bytes), bytes([3, 4, 5, 6]))
        self.lib.off_inners_updated_event(h)

    # ----- array[N, string] / array[N, primitive] -----

    def test_fixed_str_array_result(self):
        r = self.lib.fixed_str_array_request("tag")
        self.assertTrue(r.is_ok())
        self.assertEqual(list(r.value.tags), ["tag-0", "tag-1", "tag-2", "tag-3"])

    def test_set_tags_array_param(self):
        r = self.lib.set_tags_request(["alpha", "beta", "", "delta"])
        self.assertTrue(r.is_ok())
        self.assertEqual(r.value.joined, "alpha|beta||delta")

    def test_sum_prim_array_param(self):
        r = self.lib.sum_prim_array_request([10, 20, 30, 40])
        self.assertTrue(r.is_ok())
        self.assertEqual(r.value.total, 100)

    # ----- array[N, Object] event -----

    def test_fixed_obj_array_event(self):
        received: list[list[Slot]] = []
        evt = threading.Event()

        def cb(_lib, slots):
            received.append([Slot(idx=s.idx, name=s.name) for s in slots])
            evt.set()

        h = self.lib.on_fixed_obj_array_event(cb)
        self.lib.trigger_fixed_obj_array_request(100)
        self.assertTrue(evt.wait(2.0))
        self.assertEqual(len(received), 1)
        snap = received[0]
        self.assertEqual(len(snap), 4)
        self.assertEqual(snap[0].idx, 100)
        self.assertEqual(snap[0].name, "alpha")
        self.assertEqual(snap[2].name, "")
        self.assertEqual(snap[3].idx, 103)
        self.assertEqual(snap[3].name, "delta with spaces")
        self.lib.off_fixed_obj_array_event(h)

    # ----- Last-three-❓ probes -----

    def test_nested_obj_inline_field(self):
        r = self.lib.nested_obj_request("k", "v")
        self.assertTrue(r.is_ok())
        self.assertEqual(r.value.label, "k=v")
        self.assertEqual(r.value.nested.key, "k")
        self.assertEqual(r.value.nested.value, "v")

    def test_set_slots_obj_array_param(self):
        slots = [
            Slot(idx=1, name="alpha"),
            Slot(idx=2, name="beta"),
            Slot(idx=3, name=""),
            Slot(idx=4, name="delta"),
        ]
        r = self.lib.set_slots_request(slots)
        self.assertTrue(r.is_ok())
        self.assertEqual(r.value.summary, "alpha|beta||delta")

    def test_str_array_event(self):
        received: list[list[str]] = []
        evt = threading.Event()

        def cb(_lib, words):
            received.append([str(w) for w in words])
            evt.set()

        h = self.lib.on_str_array_event(cb)
        self.lib.trigger_str_array_request("word")
        self.assertTrue(evt.wait(2.0))
        self.assertEqual(len(received), 1)
        snap = received[0]
        self.assertEqual(snap, ["word-0", "word-1", "word-2", "word-3"])
        self.lib.off_str_array_event(h)


# ---------------------------------------------------------------------------
# Associative containers — Table[K, V]
# ---------------------------------------------------------------------------


class TestTableTypes(unittest.TestCase):
    def setUp(self):
        self.lib = _make_lib()

    def tearDown(self):
        self.lib.shutdown()

    def test_map_result_all_key_flavors(self):
        r = self.lib.map_result_request(3)
        self.assertTrue(r.is_ok(), r.error)
        v = r.value
        # string keys
        self.assertEqual(v.strKeyed, {"key-0": 0, "key-1": 1, "key-2": 2})
        # int32 keys — rebuilt from text keys
        self.assertEqual(v.intKeyed, {0: "val-0", 1: "val-1", 2: "val-2"})
        # char keys (char maps to 1-char str)
        self.assertEqual(v.charKeyed, {"a": 0, "b": 2, "c": 4})
        # enum keys — ordinal on the wire, rebuilt to Priority members
        self.assertEqual(
            v.enumKeyed,
            {Priority.pLow: 0, Priority.pMedium: 1, Priority.pHigh: 2},
        )
        # distinct int32 keys
        self.assertEqual(v.jobKeyed, {0: 0, 1: 3, 2: 6})

    def test_map_result_empty(self):
        r = self.lib.map_result_request(0)
        self.assertTrue(r.is_ok(), r.error)
        self.assertEqual(r.value.strKeyed, {})
        self.assertEqual(r.value.enumKeyed, {})

    def test_map_param_roundtrip(self):
        r = self.lib.map_param_request({"x": 10, "y": 20, "z": 30})
        self.assertTrue(r.is_ok(), r.error)
        self.assertEqual(r.value.total, 60)
        self.assertEqual(r.value.joined, "x|y|z")

    def test_map_event(self):
        received = []
        evt = threading.Event()

        def cb(_lib, counts):
            received.append(dict(counts))
            evt.set()

        h = self.lib.on_map_event(cb)
        self.lib.map_param_request({"a": 1, "b": 2})
        self.assertTrue(evt.wait(2.0))
        self.assertEqual(received, [{"a": 1, "b": 2}])
        self.lib.off_map_event(h)


class TestAliasAndByteGaps(unittest.TestCase):
    """Pure-alias (ContentTopic = string) in every direction, plus the
    seq[byte]/Option[seq[byte]] event + param cells. These lock the
    type-resolver alias fix and the seq[byte] wire mapping against
    regression across all wrappers."""

    def setUp(self):
        self.lib = _make_lib()

    def tearDown(self):
        self.lib.shutdown()

    # ----- pure alias: param (in) + field (out) + seq[alias] (out) -----

    def test_alias_field_request(self):
        r = self.lib.alias_field_request("/waku/2/default", 3)
        self.assertTrue(r.is_ok())
        self.assertEqual(r.value.topic, "/waku/2/default")
        self.assertEqual(
            list(r.value.topics),
            ["/waku/2/default/0", "/waku/2/default/1", "/waku/2/default/2"],
        )

    def test_alias_field_request_empty_seq(self):
        r = self.lib.alias_field_request("topic", 0)
        self.assertTrue(r.is_ok())
        self.assertEqual(r.value.topic, "topic")
        self.assertEqual(list(r.value.topics), [])

    # ----- pure alias in an event payload -----

    def test_alias_event(self):
        received: list[tuple] = []
        evt = threading.Event()

        def cb(_lib, topic, topics):
            received.append((topic, list(topics)))
            evt.set()

        h = self.lib.on_alias_event(cb)
        self.lib.trigger_alias_event_request("/t", 2)
        self.assertTrue(evt.wait(2.0))
        self.assertEqual(len(received), 1)
        self.assertEqual(received[0][0], "/t")
        self.assertEqual(received[0][1], ["/t/0", "/t/1"])
        self.lib.off_alias_event(h)

    # ----- top-level seq[byte] in an event payload -----

    def test_byte_seq_event(self):
        received: list[bytes] = []
        evt = threading.Event()

        def cb(_lib, data):
            received.append(bytes(data))
            evt.set()

        h = self.lib.on_byte_seq_event(cb)
        self.lib.trigger_byte_events_request(5, True)
        self.assertTrue(evt.wait(2.0))
        self.assertEqual(received[0], bytes([0, 1, 2, 3, 4]))
        self.lib.off_byte_seq_event(h)

    # ----- Option[seq[byte]] in an event payload -----

    def test_opt_byte_seq_event_present(self):
        received: list = []
        evt = threading.Event()

        def cb(_lib, value):
            received.append(value)
            evt.set()

        h = self.lib.on_opt_byte_seq_event(cb)
        self.lib.trigger_byte_events_request(0, True)
        self.assertTrue(evt.wait(2.0))
        v = received[0]
        self.assertIsNotNone(v)
        self.assertEqual(bytes(v) if isinstance(v, list) else v, bytes([1, 2, 3, 4]))
        self.lib.off_opt_byte_seq_event(h)

    def test_opt_byte_seq_event_absent(self):
        received: list = []
        evt = threading.Event()

        def cb(_lib, value):
            received.append(value)
            evt.set()

        h = self.lib.on_opt_byte_seq_event(cb)
        self.lib.trigger_byte_events_request(0, False)
        self.assertTrue(evt.wait(2.0))
        self.assertIsNone(received[0])
        self.lib.off_opt_byte_seq_event(h)

    # ----- Opt[seq[byte]] in an event payload (parity with Option) -----

    def test_opt_wrap_byte_seq_event_present(self):
        received: list = []
        evt = threading.Event()

        def cb(_lib, value):
            received.append(value)
            evt.set()

        h = self.lib.on_opt_wrap_byte_seq_event(cb)
        self.lib.trigger_byte_events_request(0, True)
        self.assertTrue(evt.wait(2.0))
        v = received[0]
        self.assertIsNotNone(v)
        self.assertEqual(bytes(v) if isinstance(v, list) else v, bytes([1, 2, 3, 4]))
        self.lib.off_opt_wrap_byte_seq_event(h)

    def test_opt_wrap_byte_seq_event_absent(self):
        received: list = []
        evt = threading.Event()

        def cb(_lib, value):
            received.append(value)
            evt.set()

        h = self.lib.on_opt_wrap_byte_seq_event(cb)
        self.lib.trigger_byte_events_request(0, False)
        self.assertTrue(evt.wait(2.0))
        self.assertIsNone(received[0])
        self.lib.off_opt_wrap_byte_seq_event(h)

    # ----- Option[seq[byte]] as an input param -----

    def test_opt_byte_param_present(self):
        r = self.lib.opt_byte_param_request(bytes([9, 8, 7]))
        self.assertTrue(r.is_ok())
        self.assertEqual(r.value.length, 3)

    def test_opt_byte_param_absent(self):
        r = self.lib.opt_byte_param_request(None)
        self.assertTrue(r.is_ok())
        self.assertEqual(r.value.length, -1)

    # ----- proc-sugar scalar payloads (alias / distinct) -----

    def test_proc_sugar_alias_payload(self):
        # ContentTopic = string; proc-sugar payload exposed as bare str.
        r = self.lib.echo_topic("/waku/2/x")
        self.assertTrue(r.is_ok(), r.error)
        self.assertEqual(r.value, "/waku/2/x/echo")

    def test_proc_sugar_distinct_payload(self):
        # JobId = distinct int32; proc-sugar payload exposed as bare int.
        r = self.lib.next_job(5)
        self.assertTrue(r.is_ok(), r.error)
        self.assertEqual(r.value, 6)

    def test_proc_sugar_seq_payload(self):
        # seq[ContentTopic] proc-sugar payload exposed as list[str].
        r = self.lib.list_topics("/t", 3)
        self.assertTrue(r.is_ok(), r.error)
        self.assertEqual(list(r.value), ["/t/0", "/t/1", "/t/2"])

    def test_store_like_present(self):
        # Option[Epoch] (int64 alias), seq[Hash32] / Option[Key32]
        # (array[32,byte] aliases). Field names + array mapping must survive.
        r = self.lib.store_like_request(True)
        self.assertTrue(r.is_ok(), r.error)
        self.assertEqual(r.value.startTime, 1700)
        self.assertEqual(len(r.value.hashes), 1)
        self.assertEqual(bytes(r.value.hashes[0]), bytes(range(32)))
        self.assertIsNotNone(r.value.cursor)
        self.assertEqual(bytes(r.value.cursor), bytes(255 - i for i in range(32)))

    def test_store_like_absent(self):
        r = self.lib.store_like_request(False)
        self.assertTrue(r.is_ok(), r.error)
        self.assertIsNone(r.value.startTime)
        self.assertEqual(len(r.value.hashes), 0)
        self.assertIsNone(r.value.cursor)

    def test_proc_sugar_object_payload(self):
        # proc-sugar returning a standalone object (GetRow -> RowData).
        r = self.lib.get_row("abc")
        self.assertTrue(r.is_ok(), r.error)
        self.assertEqual(r.value.id, 3)
        self.assertEqual(r.value.label, "row:abc")

    def test_proc_sugar_bare_primitive(self):
        # proc-sugar returning a bare primitive -> the simple value, no wrapper.
        rb = self.lib.is_ready()
        self.assertTrue(rb.is_ok(), rb.error)
        self.assertEqual(rb.value, True)
        ri = self.lib.double_it(21)
        self.assertTrue(ri.is_ok(), ri.error)
        self.assertEqual(ri.value, 42)



class TestSchemaHash(unittest.TestCase):
    """<lib>_verifySchema: wrapper fingerprint vs the loaded library."""

    ENV = "TYPEMAPPINGTESTLIB_SKIP_SCHEMA_CHECK"

    def tearDown(self) -> None:
        os.environ.pop(self.ENV, None)

    def test_schema_hash_verify(self) -> None:
        import ctypes

        import typemappingtestlib as tm

        ours = Typemappingtestlib.schema_hash()
        self.assertEqual(len(ours), 32)
        lib_hash = ctypes.create_string_buffer(33)
        self.assertEqual(tm._LIB.typemappingtestlib_verifySchema(ours.encode(), lib_hash), 0)
        self.assertEqual(lib_hash.value.decode(), ours)

        bad = ("1" if ours[0] == "0" else "0") + ours[1:]
        self.assertEqual(tm._LIB.typemappingtestlib_verifySchema(bad.encode(), None), -14)
        os.environ[self.ENV] = "1"
        self.assertEqual(tm._LIB.typemappingtestlib_verifySchema(bad.encode(), None), 1)
        del os.environ[self.ENV]
        self.assertEqual(tm._LIB.typemappingtestlib_verifySchema(bad.encode(), None), -14)

    def test_create_context_reports_mismatch(self) -> None:
        import typemappingtestlib as tm

        saved = tm._SCHEMA_HASH
        try:
            tm._SCHEMA_HASH = b"0" * 32
            lib = Typemappingtestlib()
            r = lib.create_context()
            self.assertFalse(r.is_ok())
            self.assertIn("schema mismatch", r.error)
            os.environ[self.ENV] = "1"
            r = lib.create_context()
            self.assertTrue(r.is_ok(), r.error)
            lib.shutdown()
        finally:
            tm._SCHEMA_HASH = saved


if __name__ == "__main__":
    unittest.main(verbosity=2)
