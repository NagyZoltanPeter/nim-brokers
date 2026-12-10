## `<lib>_shutdown(ctx)` called from inside a foreign callback is refused.
##
## Both foreign callback kinds — event callbacks (`_subscribe`) and async
## response callbacks (`_callAsync`) — run on the context's delivery thread.
## `_shutdown` joins that thread and frees the context state it returns into.
## Before the guard, a call from a callback joined itself (`EDEADLK`, ignored on
## POSIX) and the delivery thread then read the freed thread arg — a
## heap-use-after-free in `eventCourierPoll` / `respCourierPoll` under ASAN; on
## Windows it would hang in `WaitForSingleObject` on its own handle.
##
## Now `_shutdown` returns `-2` on the context's own threads and leaves the
## context untouched. These tests drive the generated C exports as ordinary Nim
## procs (no .so load), check the `-2`, check the context still serves calls,
## and shut it down normally from the test thread.

import std/[atomics, os]
import results
import testutils/unittests
import brokers/[event_broker, request_broker, broker_context, api_library]
import brokers/internal/api_cbor_codec

RequestBroker(API):
  type InitializeRequest = object
    initialized*: bool

  proc signature*(
    configPath: string
  ): Future[Result[InitializeRequest, string]] {.async.}

RequestBroker(API):
  type ShutdownRequest = object
    status*: int32

  proc signature*(): Future[Result[ShutdownRequest, string]] {.async.}

EventBroker(API):
  type Ping = object
    seqNo*: int32

RequestBroker(API):
  type TriggerPing = object
    ok*: bool

  proc signature*(n: int32): Future[Result[TriggerPing, string]] {.async.}

proc setupProviders(ctx: BrokerContext): Result[void, string] =
  proc initProv(
      configPath: string
  ): Future[Result[InitializeRequest, string]] {.async.} =
    return Result[InitializeRequest, string].ok(InitializeRequest(initialized: true))

  ?InitializeRequest.setProvider(ctx, initProv)

  proc shutProv(): Future[Result[ShutdownRequest, string]] {.async.} =
    return Result[ShutdownRequest, string].ok(ShutdownRequest(status: 0))

  ?ShutdownRequest.setProvider(ctx, shutProv)

  proc triggerProv(n: int32): Future[Result[TriggerPing, string]] {.async.} =
    Ping.emit(ctx, Ping(seqNo: n))
    return Result[TriggerPing, string].ok(TriggerPing(ok: true))

  ?TriggerPing.setProvider(ctx, triggerProv)

  return Result[void, string].ok()

registerBrokerLibrary:
  name:
    "sdcb"
  version:
    "0.1.0"
  initializeRequest:
    InitializeRequest
  shutdownRequest:
    ShutdownRequest

# ---------------------------------------------------------------------------
# Callback side
# ---------------------------------------------------------------------------

const NotReturned = high(int32)

var gShutdownRc: Atomic[int32] ## rc of `_shutdown` from inside the callback
var gEntered: Atomic[int] ## callback entered

proc onPingShutdown(
    ctx: uint32,
    eventName: cstring,
    payloadBuf: pointer,
    payloadLen: int32,
    userData: pointer,
) {.cdecl, gcsafe, raises: [].} =
  gEntered.store(1, moRelease)
  {.cast(gcsafe).}:
    let rc = sdcb_shutdown(ctx)
  gShutdownRc.store(rc, moRelease)

var gMainShutdownStarted: Atomic[int]

proc onPingShutdownDuringTeardown(
    ctx: uint32,
    eventName: cstring,
    payloadBuf: pointer,
    payloadLen: int32,
    userData: pointer,
) {.cdecl, gcsafe, raises: [].} =
  ## Calls `_shutdown` while the test thread's `_shutdown` of the same ctx is
  ## already in progress (it has cleared `active` and waits to join us).
  gEntered.store(1, moRelease)
  while gMainShutdownStarted.load(moAcquire) == 0:
    sleep(1)
  sleep(100) # let the test thread's `_shutdown` clear `active` first
  {.cast(gcsafe).}:
    let rc = sdcb_shutdown(ctx)
  gShutdownRc.store(rc, moRelease)

var gOtherCtx: Atomic[int] ## ctx the "other" callback shuts down

proc onPingShutdownOther(
    ctx: uint32,
    eventName: cstring,
    payloadBuf: pointer,
    payloadLen: int32,
    userData: pointer,
) {.cdecl, gcsafe, raises: [].} =
  gEntered.store(1, moRelease)
  {.cast(gcsafe).}:
    let rc = sdcb_shutdown(uint32(gOtherCtx.load(moAcquire)))
  gShutdownRc.store(rc, moRelease)

proc onRespShutdown(
    userData: pointer, reqId: uint64, status: int32, respBuf: pointer, respLen: int32
) {.cdecl, gcsafe, raises: [].} =
  gEntered.store(1, moRelease)
  let ctx = uint32(cast[uint](userData))
  {.cast(gcsafe).}:
    let rc = sdcb_shutdown(ctx)
  gShutdownRc.store(rc, moRelease)

type TriggerPingArgs = object
  n*: int32

proc encodeTrigger(n: int32): (pointer, int32) =
  let args = cborEncode(TriggerPingArgs(n: n))
  doAssert args.isOk()
  let buf = sdcb_allocBuffer(int32(args.value.len))
  if args.value.len > 0:
    copyMem(buf, unsafeAddr args.value[0], args.value.len)
  (buf, int32(args.value.len))

proc triggerPing(ctx: uint32, n: int32) =
  let (inBuf, inLen) = encodeTrigger(n)
  var respBuf: pointer = nil
  var respLen: int32 = 0
  let status =
    sdcb_call(ctx, "trigger_ping".cstring, inBuf, inLen, addr respBuf, addr respLen)
  doAssert status == 0'i32, "trigger_ping failed: " & $status
  if not respBuf.isNil:
    sdcb_freeBuffer(respBuf)

proc waitReturned(timeoutMs: int): bool =
  var waited = 0
  while waited < timeoutMs:
    if gShutdownRc.load(moAcquire) != NotReturned:
      return true
    sleep(5)
    waited += 5
  false

proc reset() =
  gShutdownRc.store(NotReturned)
  gEntered.store(0)

proc stillAliveThenShutdown(ctx: uint32): bool =
  ## The refused `_shutdown` must leave the context fully working: it still
  ## serves a request, and a normal `_shutdown` from this thread succeeds. The
  ## sleep gives the delivery thread time to run on after the callback.
  sleep(300)
  triggerPing(ctx, 99)
  sdcb_shutdown(ctx) == 0'i32

suite "_shutdown from inside a foreign callback":
  test "event callback calls _shutdown on its own ctx -> -2, ctx intact":
    reset()
    var e: cstring = nil
    let ctx = sdcb_createContext(addr e)
    check ctx != 0'u32
    check sdcb_subscribe(ctx, "ping".cstring, onPingShutdown, nil) >= 2'u64
    triggerPing(ctx, 1)
    check waitReturned(10_000)
    check gShutdownRc.load == -2'i32
    # The callback stays subscribed and refuses again on every later event.
    check stillAliveThenShutdown(ctx)

  test "async response callback calls _shutdown on its own ctx -> -2, ctx intact":
    reset()
    var e: cstring = nil
    let ctx = sdcb_createContext(addr e)
    check ctx != 0'u32
    let (inBuf, inLen) = encodeTrigger(2)
    let rc = sdcb_callAsync(
      ctx,
      "trigger_ping".cstring,
      inBuf,
      inLen,
      1'u64,
      0'u32,
      onRespShutdown,
      cast[pointer](uint(ctx)),
    )
    check rc == 0'i32
    check waitReturned(10_000)
    check gShutdownRc.load == -2'i32
    check stillAliveThenShutdown(ctx)

  test "callback's _shutdown during another thread's teardown -> -2, not -1":
    # A wrapper reads -1 as "torn down" and frees its callback closures (Rust
    # drops its event holders) — while one of them is running here. The guard
    # must therefore answer -2 even once the entry is no longer `active`.
    reset()
    gMainShutdownStarted.store(0)
    var e: cstring = nil
    let ctx = sdcb_createContext(addr e)
    check ctx != 0'u32
    check sdcb_subscribe(ctx, "ping".cstring, onPingShutdownDuringTeardown, nil) >= 2'u64
    triggerPing(ctx, 3)
    var waited = 0
    while gEntered.load(moAcquire) == 0 and waited < 5000:
      sleep(2)
      waited += 2
    check gEntered.load(moAcquire) == 1
    gMainShutdownStarted.store(1, moRelease)
    check sdcb_shutdown(ctx) == 0'i32 # joins the callback above
    check gShutdownRc.load(moAcquire) == -2'i32

  test "_shutdown of another ctx from a callback still works":
    # Only the callback's OWN context is refused: shutting down a different
    # context from a delivery thread joins foreign threads and is legal.
    reset()
    var e1, e2: cstring = nil
    let ctxA = sdcb_createContext(addr e1)
    let ctxB = sdcb_createContext(addr e2)
    check ctxA != 0'u32
    check ctxB != 0'u32
    gOtherCtx.store(int(ctxB), moRelease)
    check sdcb_subscribe(ctxA, "ping".cstring, onPingShutdownOther, nil) >= 2'u64
    triggerPing(ctxA, 1)
    check waitReturned(10_000)
    check gShutdownRc.load == 0'i32
    check sdcb_shutdown(ctxB) == -1'i32 # already gone
    check stillAliveThenShutdown(ctxA)

  test "_shutdown on an unknown ctx still returns -1":
    check sdcb_shutdown(0xFFFF_FFF0'u32) == -1'i32
