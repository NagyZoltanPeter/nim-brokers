## API Common
## ----------
## Shared utilities for FFI API broker code generation.
##
## After the native FFI codegen surface was retired (see
## `doc/CBOR_Refactoring.md`), this module is a thin coordination layer
## that:
## - Re-exports the type schema registry and FFI mode flag
## - Owns the legacy FFI struct registry bridge
## - Owns compile-time accumulators that are shared across broker macros
##   (event counters, handler entries, cleanup proc names)
## - Provides runtime memory helpers for the FFI boundary
##
## This module is only used when compiling with `-d:BrokerFfiApi`.

{.push raises: [].}

import std/[macros, strutils]

import ./api_schema
import ./api_outdir
import ./helper/broker_utils

export api_schema
export api_outdir

# ---------------------------------------------------------------------------
# Doc-comment rendering helpers for wrapper codegen (#50)
# ---------------------------------------------------------------------------

proc cDocComment*(doc: string, indent: string = "  "): string {.compileTime.} =
  ## Render captured `##` doc text as a C/C++ `/** … */` block.
  result = ""
  if doc.len == 0:
    return
  result.add(indent & "/**\n")
  for line in doc.splitLines():
    # A literal `*/` inside the doc text would terminate the comment.
    result.add(
      if line.len == 0:
        indent & " *\n"
      else:
        indent & " * " & line.replace("*/", "* /") & "\n"
    )
  result.add(indent & " */\n")

proc lineDocComment*(doc, prefix: string, indent: string = ""): string {.compileTime.} =
  ## Render captured `##` doc text as line comments — `/// ` for Rust,
  ## `// ` for Go, `# ` for scripting-style files.
  result = ""
  if doc.len == 0:
    return
  for line in doc.splitLines():
    result.add(
      if line.len == 0:
        (indent & prefix).strip(leading = false) & "\n"
      else:
        indent & prefix & line & "\n"
    )

# ---------------------------------------------------------------------------
# FFI response status codes — single source of truth
# ---------------------------------------------------------------------------
#
# The `status` field delivered on every `_call` / `_callAsync` response, plus
# the `-6` EAGAIN return of `_callAsync`, is one wire-level code space decoded
# identically by every generated wrapper. Define it ONCE here: the Nim runtime
# uses these consts directly, and each codegen interpolates the numeric value
# into the wrapper it emits, so a code can never drift between languages.
#
# The per-function argument-validation returns (-1/-2/-3/-5/-7) are deliberately
# NOT part of this space — they are function-local (e.g. the same -1 flags a
# different NULL argument in different entry points), so a shared name would
# misrepresent them.
const
  ApiStatusOk* = 0'i32 ## success
  ApiStatusUnknownApi* = -4'i32 ## apiName not registered; payload is a UTF-8 message
  ApiStatusAgain* = -6'i32 ## async window full (EAGAIN backpressure) — retry later
  ApiStatusProviderErr* = -10'i32
    ## provider/dispatch or internal failure (e.g. serialization)
  ApiStatusShutdown* = -11'i32 ## context shut down before the response was delivered
  ApiStatusTimeout* = -12'i32 ## async dispatch exceeded its timeoutMs
  ApiStatusOneWay* = -13'i32
    ## `<lib>_callAsync` was invoked on a one-way signal name — signals carry no
    ## response, so a completion callback would deliver nothing not already known
    ## synchronously. Use the (slot-free) `<lib>_call` for signals.
  ApiStatusSchemaMismatch* = -14'i32
    ## `<lib>_verifySchema`: the wrapper's schema fingerprint differs from the
    ## library's — the wrapper was generated against a different wire schema.
  ApiStatusSchemaSkipped* = 1'i32
    ## `<lib>_verifySchema`: fingerprints differ but an opt-out env var
    ## (`BROKERS_FFI_SKIP_SCHEMA_CHECK` / `<LIB>_SKIP_SCHEMA_CHECK`) is set.
    ## Wrappers treat it as success.

  ApiShutdownOnLibThread* = -2'i32
    ## `<lib>_shutdown` only (function-local, NOT part of the status space
    ## above): called on one of the context's own library threads — inside one
    ## of its event / async-response callbacks, or from a provider. Nothing was
    ## torn down. Named so the runtime and every wrapper agree on the value.

# ---------------------------------------------------------------------------
# Wire-convention version
# ---------------------------------------------------------------------------
#
# Folded into every library's schema fingerprint (`api_schema_hash.nim`). Bump
# it whenever a CBOR codec convention changes in a way that makes old wrappers
# and new libraries disagree on the wire even with an identical declared schema:
# enum-as-ordinal, Option omission, text map keys, response envelope shape,
# status codes, call framing. Nothing else in nim-brokers affects the hash.
const BrokerFfiWireVersion* = 1

# ---------------------------------------------------------------------------
# Library name accumulator
# ---------------------------------------------------------------------------

var gApiLibraryName* {.compileTime.}: string = ""

# ---------------------------------------------------------------------------
# Compile-time accumulators for delivery thread event system
# ---------------------------------------------------------------------------

var gApiEventTypeCounter* {.compileTime.}: int = 0
  ## Auto-incrementing type ID for EventBroker(API) types.
  ## NOTE: Must be incremented directly (not via a helper proc) because the
  ## Nim VM does not persist side effects from called compileTime procs.

var gApiSharedBrokerGenerated* {.compileTime.}: bool = false
  ## Flag: has the shared RegisterEventListenerResult RequestBroker been emitted?

var gApiEventHandlerEntries* {.compileTime.}: seq[(int, string)] =
  @[] ## Accumulates (typeId, handlerProcName) pairs for the aggregate provider.

var gApiEventCleanupProcNames* {.compileTime.}: seq[string] =
  @[] ## Accumulates cleanup proc names for delivery thread teardown.

var gApiRequestCleanupProcNames* {.compileTime.}: seq[string] =
  @[] ## Accumulates cleanup proc names for request provider teardown.

var gApiEventProcessLoopShutdownProcNames* {.compileTime.}: seq[string] =
  @[] ## Accumulates async processLoop shutdown proc names for delivery thread teardown.

var gApiForeignGcHelperEmitted* {.compileTime.}: bool = false
  ## Flag: has the ensureForeignThreadGc() helper been emitted?
  ## Each broker codegen module checks this before emitting the helper
  ## to avoid duplicate definitions.

# ---------------------------------------------------------------------------
# CBOR-mode dispatch table accumulator
# ---------------------------------------------------------------------------

type CborRequestEntry* = object
  apiName*: string ## Wire name foreign callers pass to `<lib>_call`.
  adapterProc*: string ## Identifier of the generated adapter proc.
  responseTypeName*: string
    ## Nim type name for the response payload
    ## (e.g. "GetStatus"). Foreign-language wrapper codegen consumes this
    ## to emit typed return signatures. Empty if not yet populated by an
    ## older caller path.
  argFields*: seq[(string, string)]
    ## (paramName, nimType) pairs from
    ## the request signature, in declaration order. Empty for zero-arg
    ## requests. Wrapper codegen turns this into the typed method
    ## signature and the args struct mirroring the synthetic Nim
    ## `<Type>CborArgs` object.
  returnsInterface*: string
    ## reduced-A: name of the BrokerInterface(API) this request *creates and
    ## returns an instance of* (e.g. "IWidget"), or "" for a normal request.
    ## When set, the wire `ok` value is a bare uint32 (the sub-instance's
    ## BrokerContext); wrapper codegen emits a method returning the typed
    ## sub-wrapper class built from that ctx instead of a decoded payload.
  doc*: string
    ## Doc-comment text captured from the broker declaration (#50). Wrapper
    ## codegen propagates it onto the generated method in every language
    ## and onto the CDDL rules.

var gApiCborRequestEntries* {.compileTime.}: seq[CborRequestEntry] = @[]
  ## Accumulated by `RequestBroker(API)` expansions.
  ## `registerBrokerLibrary` drains this list to emit the per-library
  ## `Table[string, CborApiAdapter]` and the `<lib>_call` dispatch.

type CborEventEntry* = object
  apiName*: string ## Wire eventName foreign callers pass to `<lib>_subscribe`.
  typeName*: string ## Nim type identifier for the event payload.
  doc*: string ## Doc-comment text captured from the broker declaration (#50).

var gApiCborEventEntries* {.compileTime.}: seq[CborEventEntry] = @[]
  ## Accumulated by `EventBroker(API)` expansions.
  ## `registerBrokerLibrary` reads this list to generate per-event
  ## listener installers and the `<lib>CborIsKnownEvent` predicate. As
  ## with `gApiCborRequestEntries`, this list is read but not reset —
  ## Nim's compile-time VM aliases `let` copies of seqs back to the
  ## source.

proc registerCborEventEntry*(
    apiName, typeName: string, doc: string = ""
) {.compileTime.} =
  ## Register an event for the next library's CBOR-mode subscribe surface.
  for entry in gApiCborEventEntries:
    if entry.apiName == apiName:
      let ownerNew = interfaceOwningEventType(typeName)
      let ownerOld = interfaceOwningEventType(entry.typeName)
      let ifaceHint =
        if ownerNew.len > 0 or ownerOld.len > 0:
          " ('" & typeName & "' in interface " &
            (if ownerNew.len > 0: ownerNew else: "<library>") & " vs '" & entry.typeName &
            "' in interface " & (if ownerOld.len > 0: ownerOld else: "<library>") & ")"
        else:
          ""
      error(
        "CBOR FFI: duplicate event apiName '" & apiName & "' (already registered by '" &
          entry.typeName & "')" & ifaceHint & ". " &
          "Each EventBroker(API) must have a unique event type name."
      )
  gApiCborEventEntries.add(
    CborEventEntry(apiName: apiName, typeName: typeName, doc: doc)
  )

type CborSignalEntry* = object
  ## A `SignalBroker(API)` entry. A signal is one-way: `<lib>_call` enqueues
  ## the payload and returns immediately (no response slot, no round trip);
  ## `<lib>_callAsync` rejects it. A DISTINCT accumulator from
  ## `CborRequestEntry` — the empty-responseTypeName sentinel already means
  ## "skip" in hpp codegen, so signals must not reuse that shape.
  apiName*: string ## Wire name foreign callers pass to `<lib>_call`.
  adapterProc*: string ## Identifier of the generated signal adapter proc.
  typeName*: string ## Nim type identifier for the signal payload.
  doc*: string ## Doc-comment text captured from the broker declaration (#50).

var gApiCborSignalEntries* {.compileTime.}: seq[CborSignalEntry] = @[]
  ## Accumulated by `SignalBroker(API)` expansions. `registerBrokerLibrary`
  ## reads this list to wire the slot-free `<lib>_call` signal path and the
  ## per-language `signal_<name>()` wrapper methods.

proc registerCborSignalEntry*(
    apiName, adapterProc, typeName: string, doc: string = ""
) {.compileTime.} =
  ## Register a CBOR signal adapter for the next library. Signal apiNames share
  ## the same wire namespace as requests (both are dispatched by `<lib>_call`),
  ## so a duplicate against either list is a collision.
  for entry in gApiCborSignalEntries:
    if entry.apiName == apiName:
      error(
        "CBOR FFI: duplicate signal apiName '" & apiName & "' (already registered by '" &
          entry.adapterProc & "'). Each SignalBroker(API) must have a unique type name."
      )
  for entry in gApiCborRequestEntries:
    if entry.apiName == apiName:
      error(
        "CBOR FFI: signal apiName '" & apiName &
          "' collides with a request of the same name. `<lib>_call` dispatches " &
          "both, so their wire names must be distinct."
      )
  gApiCborSignalEntries.add(
    CborSignalEntry(
      apiName: apiName, adapterProc: adapterProc, typeName: typeName, doc: doc
    )
  )

proc registerCborRequestEntry*(
    apiName, adapterProc: string,
    responseTypeName: string = "",
    argFields: seq[(string, string)] = @[],
    returnsInterface: string = "",
    doc: string = "",
) {.compileTime.} =
  ## Register a CBOR request adapter for the next library that calls
  ## `registerBrokerLibrary`. Detects duplicate apiNames at compile time
  ## so two requests can't shadow each other on the wire.
  for entry in gApiCborRequestEntries:
    if entry.apiName == apiName:
      # reduced-A: name the owning interfaces when the collision spans two
      # BrokerInterface(API) declarations (apiNames are globally unique across
      # the whole library, not per interface).
      let ownerNew = interfaceOwningRequestType(responseTypeName)
      let ownerOld = interfaceOwningRequestType(entry.responseTypeName)
      let ifaceHint =
        if ownerNew.len > 0 or ownerOld.len > 0:
          " ('" & responseTypeName & "' in interface " &
            (if ownerNew.len > 0: ownerNew else: "<library>") & " vs '" &
            entry.responseTypeName & "' in interface " &
            (if ownerOld.len > 0: ownerOld else: "<library>") & ")"
        else:
          ""
      error(
        "CBOR FFI: duplicate request apiName '" & apiName & "' (already registered by '" &
          entry.adapterProc & "')" & ifaceHint & ". " &
          "Each RequestBroker(API) must have a unique response type name."
      )
  gApiCborRequestEntries.add(
    CborRequestEntry(
      apiName: apiName,
      adapterProc: adapterProc,
      responseTypeName: responseTypeName,
      argFields: argFields,
      returnsInterface: returnsInterface,
      doc: doc,
    )
  )

# ---------------------------------------------------------------------------
# Legacy FFI struct registry bridge
# ---------------------------------------------------------------------------

var gApiFfiStructs* {.compileTime.}: seq[(string, seq[(string, string)])] = @[]
  ## Legacy registry. Kept for backward compatibility with existing ApiType usage.
  ## New code should use `gApiTypeRegistry` from `api_schema` instead.

proc registerApiFfiStruct*(
    typeName: string, fields: seq[(string, string)]
) {.compileTime.} =
  ## Register a type in both the legacy and new registries.
  gApiFfiStructs.add((typeName, fields))
  registerFromFieldTuples(typeName, fields)

proc lookupFfiStruct*(typeName: string): seq[(string, string)] {.compileTime.} =
  ## Look up type fields. Checks the new type registry first, then falls back
  ## to the legacy registry for backward compatibility.
  if isTypeRegistered(typeName):
    return lookupTypeFields(typeName)
  for (name, fields) in gApiFfiStructs:
    if name == typeName:
      return fields
  error(
    "Type '" & typeName & "' not registered. " &
      "Define it as a plain Nim type before the broker macro, " &
      "or declare it with `ApiType:` for explicit registration."
  )

{.pop.}

# ---------------------------------------------------------------------------
# Runtime memory helpers
# ---------------------------------------------------------------------------

proc allocCStringCopy*(s: string): cstring =
  ## Allocates a copy of a Nim string as a shared C string.
  ## The caller frees it via the generated FFI free helpers, which may run on
  ## a different thread than the allocation site under --mm:refc.
  if s.len == 0:
    return nil
  let buf = cast[cstring](allocShared(s.len + 1))
  copyMem(buf, unsafeAddr s[0], s.len)
  cast[ptr char](cast[int](buf) + s.len)[] = '\0'
  buf

proc freeCString*(s: cstring) =
  ## Frees a C string previously allocated by allocCStringCopy.
  if not s.isNil:
    deallocShared(s)

# ---------------------------------------------------------------------------
# Shared-memory string helpers for cross-thread event data
# ---------------------------------------------------------------------------

proc allocSharedCString*(s: string): cstring =
  ## Allocate a C string copy in shared memory (safe for cross-thread use).
  allocCStringCopy(s)

proc freeSharedCString*(s: cstring) =
  ## Free a C string allocated by `allocSharedCString`.
  freeCString(s)

# ---------------------------------------------------------------------------
# Schema-check opt-out env lookup — allocation-free
# ---------------------------------------------------------------------------
#
# Used by the generated `<lib>_verifySchema`, which may run before
# `<lib>_initialize` and on an unregistered foreign thread, so it must not touch
# the Nim heap: no `std/os.getEnv` (returns a heap `string`). Windows reads the
# OS env block, not the CRT's startup copy, so values set later via
# `SetEnvironmentVariableW` (Go, Rust, Python's `_wputenv`) are seen.

when defined(windows):
  proc brokerGetEnvVarA*(
    name: cstring, buf: ptr char, size: uint32
  ): uint32 {.importc: "GetEnvironmentVariableA", stdcall, header: "<windows.h>".}

else:
  proc brokerCGetEnv*(
    name: cstring
  ): cstring {.importc: "getenv", header: "<stdlib.h>".}

template brokerEnvFlagSet(name: cstring): bool =
  ## True when env var `name` is set to a non-empty value other than "0".
  ## A template, so the caller's code calls only the importc function — no Nim
  ## proc call, hence no goto-exception error-flag (threadvar) check after it.
  when defined(windows):
    var buf: array[2, char]
    let n = brokerGetEnvVarA(name, addr buf[0], 2)
    # 0 = unset; 1 = one-char value in buf; >= 2 = longer value (required size).
    n >= 2'u32 or (n == 1'u32 and buf[0] != '0')
  else:
    let p = brokerCGetEnv(name)
    not p.isNil and p[0] != '\0' and not (p[0] == '0' and p[1] == '\0')

template brokerSkipSchemaCheck*(libEnvName: cstring): bool =
  ## Opt-out for `<lib>_verifySchema`: the generic
  ## `BROKERS_FFI_SKIP_SCHEMA_CHECK` or the per-library `<LIB>_SKIP_SCHEMA_CHECK`.
  brokerEnvFlagSet("BROKERS_FFI_SKIP_SCHEMA_CHECK") or brokerEnvFlagSet(libEnvName)

# ---------------------------------------------------------------------------
# Foreign thread GC helper — emitted once per compilation unit
# ---------------------------------------------------------------------------

proc emitEnsureForeignThreadGc*(): NimNode {.compileTime.} =
  ## Returns the AST for the per-thread foreign thread GC registration helper.
  ## Call this from each broker codegen module; it emits the helper only once
  ## per compilation unit (guarded by `gApiForeignGcHelperEmitted`).
  if gApiForeignGcHelperEmitted:
    return newStmtList()

  gApiForeignGcHelperEmitted = true

  let tvGcReg = genSym(nskVar, "gForeignGcRegistered")
  let ensureIdent = ident("ensureForeignThreadGc")

  result = quote:
    var `tvGcReg` {.threadvar.}: bool

    proc `ensureIdent`() {.inline.} =
      when compileOption("app", "lib"):
        if not `tvGcReg`:
          when declared(setupForeignThreadGc):
            # setupForeignThreadGc already registers the thread with the GC
            # and sets the stack bottom on modern Nim (>= 1.6).  Manually
            # calling nimGC_setStackBottom on top of it can corrupt GC state.
            setupForeignThreadGc()
          else:
            # Fallback for very old Nim versions that lack setupForeignThreadGc.
            when declared(nimGC_setStackBottom):
              var locals {.volatile, noinit.}: pointer
              locals = addr(locals)
              nimGC_setStackBottom(locals)
          `tvGcReg` = true
