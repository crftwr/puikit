"""The Windows share sheet for files (capability ``os_share``).

The sheet is the one Explorer's **Share** opens (Nearby Sharing, mail,
Phone Link, the installed apps). A desktop app reaches it through WinRT's
``DataTransferManager``, bound to a window with
``IDataTransferManagerInterop``:

1. ``GetForWindow(hwnd)`` gives the window's manager; a ``DataRequested``
   handler is added to it once per window.
2. ``share`` turns each path into a ``StorageFile``
   (``StorageFile.GetFileFromPathAsync``, waited for here) and keeps them as
   the window's pending share, then calls ``ShowShareUIForWindow(hwnd)``.
3. Windows raises ``DataRequested``; the handler gives the request's data
   package a title and the files (``SetStorageItemsReadOnly`` with an
   ``IIterable<IStorageItem>`` built here), and the sheet shows them.

Explorer's own route, the shell verb ``Windows.ModernShare``, was tried
first: invoked from an app's context menu it fails with "invalid window
handle" (it expects to be sited in an Explorer view), so it is not used.

No ``comtypes``/``pywinrt``, as in the rest of the backend: WinRT calls go by
vtable index through ``ComPtr.call``, and the two objects Windows calls back
- the event handler and the iterable (with its iterator) - are hand-built
vtables, as ``_win32_dragdrop`` builds ``IDataObject``. A parameterized
interface's IID is derived from its signature as WinRT does (:func:`piid`).

Called on the UI thread (an STA). The handler and the pending share stay
referenced per window until the next share replaces them, since the sheet
may read the items after ``ShowShareUIForWindow`` has returned.
"""

from __future__ import annotations

import ctypes
import logging
import os
import time
import uuid
from typing import Any, Callable

from ._win32_native import GUID, ComPtr, hresult_ok

logger = logging.getLogger(__name__)

combase = ctypes.WinDLL("combase")
combase.WindowsCreateString.restype = ctypes.c_int32
combase.WindowsCreateString.argtypes = [ctypes.c_wchar_p, ctypes.c_uint32, ctypes.POINTER(ctypes.c_void_p)]
combase.WindowsDeleteString.restype = ctypes.c_int32
combase.WindowsDeleteString.argtypes = [ctypes.c_void_p]
combase.RoGetActivationFactory.restype = ctypes.c_int32
combase.RoGetActivationFactory.argtypes = [ctypes.c_void_p, ctypes.POINTER(GUID), ctypes.POINTER(ctypes.c_void_p)]

S_OK = 0
E_NOINTERFACE = -2147467262  # 0x80004002
E_BOUNDS = -2147483637       # 0x8000000B

IID_IUnknown = GUID.from_str("00000000-0000-0000-c000-000000000046")
IID_IInspectable = GUID.from_str("af86e2e0-b12d-4c6a-9c5a-d7aa65101e90")
IID_IAgileObject = GUID.from_str("94ea2b94-e9cc-49e0-c0ff-ee64ca8f5b90")
IID_IAsyncInfo = GUID.from_str("00000036-0000-0000-c000-000000000046")
IID_IDataTransferManagerInterop = GUID.from_str("3a3dcd6c-3eab-43dc-bcde-45671ce800c8")
IID_IDataTransferManager = GUID.from_str("a5caee9b-8708-49d1-8d36-67d25a8da00c")
IID_IStorageFileStatics = GUID.from_str("5984c710-daf2-43c8-8bb4-a4d3eacfd03f")
IID_IStorageItem = GUID.from_str("4207a996-ca2f-42f7-bde8-8b10457a7f30")

_DATA_REQUESTED_ARGS = "cb8ba807-6ac5-43c9-8ac5-9ba232163182"
_PINTERFACE_NS = uuid.UUID("11f47ad5-7b73-42c0-abae-878b1e16adee")


def piid(signature: str) -> GUID:
    """The IID of a parameterized WinRT interface: a version-5 UUID of its
    type signature in WinRT's namespace, as the MIDL compiler derives it."""
    return GUID.from_str(str(uuid.uuid5(_PINTERFACE_NS, signature)))


#: TypedEventHandler<DataTransferManager, DataRequestedEventArgs>.
IID_DataRequestedHandler = piid(
    "pinterface({9de1c534-6ae1-11e0-84e1-18a905bcc53f};"
    "rc(Windows.ApplicationModel.DataTransfer.DataTransferManager;{a5caee9b-8708-49d1-8d36-67d25a8da00c});"
    "rc(Windows.ApplicationModel.DataTransfer.DataRequestedEventArgs;{%s}))" % _DATA_REQUESTED_ARGS)
#: IIterable<IStorageItem> and IIterator<IStorageItem>.
IID_IterableStorageItem = piid(
    "pinterface({faa585ea-6214-4217-afda-7f46de5869b3};{4207a996-ca2f-42f7-bde8-8b10457a7f30})")
IID_IteratorStorageItem = piid(
    "pinterface({6a79e863-4300-459a-9966-cbb660963ee1};{4207a996-ca2f-42f7-bde8-8b10457a7f30})")

# Vtable indexes (IUnknown 0-2, IInspectable 3-5).
_INTEROP_GET_FOR_WINDOW = 3            # IDataTransferManagerInterop
_INTEROP_SHOW_SHARE_UI = 4
_DTM_ADD_DATA_REQUESTED = 6            # IDataTransferManager
_ARGS_GET_REQUEST = 6                  # IDataRequestedEventArgs
_REQUEST_GET_DATA = 6                  # IDataRequest
_PACKAGE_GET_PROPERTIES = 7            # IDataPackage
_PACKAGE_SET_STORAGE_ITEMS_READ_ONLY = 22
_PROPS_PUT_TITLE = 7                   # IDataPackagePropertySet
_STATICS_GET_FILE_FROM_PATH = 6        # IStorageFileStatics
_ASYNC_GET_RESULTS = 8                 # IAsyncOperation<StorageFile>
_INFO_GET_STATUS = 7                   # IAsyncInfo
_ASYNC_COMPLETED, _ASYNC_STARTED = 1, 0

_PP = ctypes.POINTER(ctypes.c_void_p)


def _guid_eq(a: GUID, b: GUID) -> bool:
    return bytes(a) == bytes(b)


class _HString:
    """An HSTRING for the length of a ``with`` block."""

    def __init__(self, text: str) -> None:
        self.handle = ctypes.c_void_p()
        hr = combase.WindowsCreateString(text, len(text), ctypes.byref(self.handle))
        if not hresult_ok(hr):
            raise OSError(f"WindowsCreateString failed (0x{hr & 0xFFFFFFFF:08x})")

    def __enter__(self) -> "_HString":
        return self

    def __exit__(self, *exc) -> None:
        combase.WindowsDeleteString(self.handle)


def _factory(class_name: str, iid: GUID) -> ComPtr:
    out = ctypes.c_void_p()
    with _HString(class_name) as name:
        hr = combase.RoGetActivationFactory(name.handle, ctypes.byref(iid), ctypes.byref(out))
    if not hresult_ok(hr) or not out.value:
        raise OSError(f"no activation factory for {class_name} (0x{hr & 0xFFFFFFFF:08x})")
    return ComPtr(out.value)


def _get(obj: ComPtr, index: int, *args, argtypes: list | None = None) -> ComPtr:
    """Call a method whose last parameter is an out interface pointer."""
    out = ctypes.c_void_p()
    hr = obj.call(index, ctypes.c_int32, (argtypes or []) + [_PP], *args, ctypes.byref(out))
    if not hresult_ok(hr) or not out.value:
        raise OSError(f"WinRT call {index} failed (0x{hr & 0xFFFFFFFF:08x})")
    return ComPtr(out.value)


def _query(obj: ComPtr, iid: GUID) -> ComPtr:
    out = ctypes.c_void_p()
    hr = obj.call(0, ctypes.c_int32, [ctypes.POINTER(GUID), _PP], ctypes.byref(iid), ctypes.byref(out))
    if not hresult_ok(hr) or not out.value:
        raise OSError(f"QueryInterface failed (0x{hr & 0xFFFFFFFF:08x})")
    return ComPtr(out.value)


def _add_ref(addr: int) -> None:
    ComPtr(addr).call(1, ctypes.c_uint32, [])


# --- hand-built COM objects ---------------------------------------------------

_QI_FUNC = ctypes.WINFUNCTYPE(ctypes.c_int32, ctypes.c_void_p, ctypes.POINTER(GUID), _PP)
_REF_FUNC = ctypes.WINFUNCTYPE(ctypes.c_uint32, ctypes.c_void_p)
_GET_IIDS_FUNC = ctypes.WINFUNCTYPE(ctypes.c_int32, ctypes.c_void_p, ctypes.POINTER(ctypes.c_uint32), _PP)
_CLASS_NAME_FUNC = ctypes.WINFUNCTYPE(ctypes.c_int32, ctypes.c_void_p, _PP)
_TRUST_FUNC = ctypes.WINFUNCTYPE(ctypes.c_int32, ctypes.c_void_p, ctypes.POINTER(ctypes.c_int32))


class _ComObject:
    """A COM object whose methods are Python callables: IUnknown (answering
    ``iids``, IUnknown and IAgileObject - nothing here is bound to a
    thread), IInspectable when ``inspectable``, then ``methods`` as
    ``(WINFUNCTYPE, callable)`` in vtable order. Lives as long as the
    Python object; the reference count is kept for COM's sake only."""

    def __init__(self, iids: list[GUID], methods: list[tuple[Any, Callable]], *,
                 inspectable: bool) -> None:
        self._iids = [IID_IUnknown, IID_IAgileObject, *iids] + ([IID_IInspectable] if inspectable else [])
        self._refs = 1
        funcs: list[tuple[Any, Callable]] = [
            (_QI_FUNC, self._qi), (_REF_FUNC, self._add_ref), (_REF_FUNC, self._release)]
        if inspectable:
            funcs += [(_GET_IIDS_FUNC, self._get_iids), (_CLASS_NAME_FUNC, self._class_name),
                      (_TRUST_FUNC, self._trust)]
        funcs += methods
        self._thunks = [ftype(fn) for ftype, fn in funcs]
        self._vtbl = (ctypes.c_void_p * len(self._thunks))(
            *[ctypes.cast(t, ctypes.c_void_p).value for t in self._thunks])
        self._obj = ctypes.c_void_p(ctypes.addressof(self._vtbl))
        self.addr = ctypes.addressof(self._obj)

    def _qi(self, this, riid, ppv) -> int:
        if any(_guid_eq(riid[0], iid) for iid in self._iids):
            ppv[0] = this
            self._refs += 1
            return S_OK
        ppv[0] = None
        return E_NOINTERFACE

    def _add_ref(self, this) -> int:
        self._refs += 1
        return self._refs

    def _release(self, this) -> int:
        self._refs -= 1
        return max(self._refs, 1)

    def _get_iids(self, this, count, iids) -> int:
        count[0] = 0
        iids[0] = None
        return S_OK

    def _class_name(self, this, name) -> int:
        name[0] = None
        return S_OK

    def _trust(self, this, level) -> int:
        level[0] = 0  # BaseTrust
        return S_OK


class _StorageItems:
    """``IIterable<IStorageItem>`` over interface pointers this keeps a
    reference to; each ``First`` makes an ``IIterator`` of its own."""

    def __init__(self, items: list[ComPtr]) -> None:
        self.items = items
        self._iterators: list[_ComObject] = []
        first = ctypes.WINFUNCTYPE(ctypes.c_int32, ctypes.c_void_p, _PP)
        self.com = _ComObject([IID_IterableStorageItem], [(first, self._first)], inspectable=True)

    def _first(self, this, out) -> int:
        pos = [0]
        addrs = [i.addr for i in self.items]

        def current(this, item) -> int:
            if pos[0] >= len(addrs):
                item[0] = None
                return E_BOUNDS
            _add_ref(addrs[pos[0]])
            item[0] = addrs[pos[0]]
            return S_OK

        def has_current(this, has) -> int:
            has[0] = 1 if pos[0] < len(addrs) else 0
            return S_OK

        def move_next(this, has) -> int:
            pos[0] = min(pos[0] + 1, len(addrs))
            has[0] = 1 if pos[0] < len(addrs) else 0
            return S_OK

        def get_many(this, capacity, items, actual) -> int:
            n = 0
            while n < capacity and pos[0] < len(addrs):
                _add_ref(addrs[pos[0]])
                items[n] = addrs[pos[0]]
                n += 1
                pos[0] += 1
            actual[0] = n
            return S_OK

        p_bool = ctypes.POINTER(ctypes.c_uint8)
        it = _ComObject([IID_IteratorStorageItem], [
            (ctypes.WINFUNCTYPE(ctypes.c_int32, ctypes.c_void_p, _PP), current),
            (ctypes.WINFUNCTYPE(ctypes.c_int32, ctypes.c_void_p, p_bool), has_current),
            (ctypes.WINFUNCTYPE(ctypes.c_int32, ctypes.c_void_p, p_bool), move_next),
            (ctypes.WINFUNCTYPE(ctypes.c_int32, ctypes.c_void_p, ctypes.c_uint32, _PP,
                                ctypes.POINTER(ctypes.c_uint32)), get_many),
        ], inspectable=True)
        self._iterators.append(it)
        out[0] = it.addr
        return S_OK


class _Window:
    """One window's manager, its DataRequested handler and what it shares next."""

    def __init__(self, hwnd: int) -> None:
        global stage
        stage = "window: interop"
        interop = _factory("Windows.ApplicationModel.DataTransfer.DataTransferManager",
                           IID_IDataTransferManagerInterop)
        stage = "window: GetForWindow"
        try:
            self.manager = _get(interop, _INTEROP_GET_FOR_WINDOW, hwnd, ctypes.byref(IID_IDataTransferManager),
                                argtypes=[ctypes.c_void_p, ctypes.POINTER(GUID)])
        finally:
            interop.release()
        self.hwnd = hwnd
        self.pending: tuple[str, _StorageItems] | None = None
        #: How many times Windows asked for the data (diagnostics, tests).
        self.requests = 0
        invoke = ctypes.WINFUNCTYPE(ctypes.c_int32, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p)
        self.handler = _ComObject([IID_DataRequestedHandler], [(invoke, self._on_request)],
                                  inspectable=False)
        token = ctypes.c_int64()
        stage = "window: add_DataRequested"
        hr = self.manager.call(_DTM_ADD_DATA_REQUESTED, ctypes.c_int32,
                               [ctypes.c_void_p, ctypes.POINTER(ctypes.c_int64)],
                               self.handler.addr, ctypes.byref(token))
        if not hresult_ok(hr):
            raise OSError(f"add_DataRequested failed (0x{hr & 0xFFFFFFFF:08x})")

    def _on_request(self, this, sender, args) -> int:
        self.requests += 1
        pending = self.pending
        if pending is None:
            return S_OK
        title, items = pending
        request = package = props = None
        try:
            request = _get(ComPtr(args), _ARGS_GET_REQUEST)
            package = _get(request, _REQUEST_GET_DATA)
            props = _get(package, _PACKAGE_GET_PROPERTIES)
            with _HString(title) as text:
                hr = props.call(_PROPS_PUT_TITLE, ctypes.c_int32, [ctypes.c_void_p], text.handle)
            if not hresult_ok(hr):
                raise OSError(f"put_Title failed (0x{hr & 0xFFFFFFFF:08x})")
            hr = package.call(_PACKAGE_SET_STORAGE_ITEMS_READ_ONLY, ctypes.c_int32, [ctypes.c_void_p],
                              items.com.addr)
            if not hresult_ok(hr):
                raise OSError(f"SetStorageItemsReadOnly failed (0x{hr & 0xFFFFFFFF:08x})")
        except Exception as e:  # noqa: BLE001 - must not escape into Windows
            logger.warning("share: filling the request failed: %s", e)
        finally:
            for p in (props, package, request):
                if p is not None:
                    p.release()
        return S_OK


#: The step a share is at, for a failure's log line.
stage = ""

#: hwnd -> its _Window, made on the first share from it.
_windows: dict[int, _Window] = {}


def _storage_file(statics: ComPtr, path: str, timeout: float = 5.0) -> ComPtr:
    """``StorageFile.GetFileFromPathAsync(path)``, waited for, as IStorageItem."""
    with _HString(path) as text:
        op = _get(statics, _STATICS_GET_FILE_FROM_PATH, text.handle, argtypes=[ctypes.c_void_p])
    info = file = None
    try:
        info = _query(op, IID_IAsyncInfo)
        status = ctypes.c_int32(_ASYNC_STARTED)
        end = time.monotonic() + timeout
        while True:
            hr = info.call(_INFO_GET_STATUS, ctypes.c_int32, [ctypes.POINTER(ctypes.c_int32)],
                           ctypes.byref(status))
            if not hresult_ok(hr) or status.value != _ASYNC_STARTED or time.monotonic() > end:
                break
            time.sleep(0.005)
        if status.value != _ASYNC_COMPLETED:
            raise OSError(f"no StorageFile for {path} (status {status.value})")
        file = _get(op, _ASYNC_GET_RESULTS)
        return _query(file, IID_IStorageItem)
    finally:
        for p in (file, info, op):
            if p is not None:
                p.release()


def _title(paths: list[str]) -> str:
    names = [os.path.basename(p) or p for p in paths]
    return names[0] if len(names) == 1 else f"{names[0]} (+{len(names) - 1})"


def share(paths: list[str], hwnd: int) -> bool:
    """Show the share sheet for ``paths`` (local files) over ``hwnd``. True
    when the sheet was asked for."""
    if not hwnd:
        return False
    global stage
    try:
        stage = "window"
        window = _windows.get(hwnd)
        if window is None:
            window = _windows[hwnd] = _Window(hwnd)
        stage = "statics"
        statics = _factory("Windows.Storage.StorageFile", IID_IStorageFileStatics)
        try:
            stage = "files"
            items = [_storage_file(statics, str(p)) for p in paths]
        finally:
            statics.release()
        stage = "show"
        previous = window.pending
        window.pending = (_title(paths), _StorageItems(items))
        if previous is not None:
            for item in previous[1].items:
                item.release()
        interop = _factory("Windows.ApplicationModel.DataTransfer.DataTransferManager",
                           IID_IDataTransferManagerInterop)
        try:
            hr = interop.call(_INTEROP_SHOW_SHARE_UI, ctypes.c_int32, [ctypes.c_void_p], hwnd)
        finally:
            interop.release()
        if not hresult_ok(hr):
            logger.warning("share: ShowShareUIForWindow failed (0x%08x)", hr & 0xFFFFFFFF)
            return False
        return True
    except OSError as e:
        logger.warning("share: %s (at %s)", e, stage)
        return False
