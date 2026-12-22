# Storage backends

`Storage` is what each side of an operation resolves to: a local path, an S3
bucket/prefix, a caller-supplied stream, or an application's own backend. This
page specifies the abstract contract, the capability declaration that gates it,
the built-in implementations, and the override seams of the local
directory walk.

The walkthrough for writing a backend is
[`../library/custom-storage.md`](../library/custom-storage.md), the narrative
treatment of the stream wrappers is
[`../library/streams.md`](../library/streams.md), and the seam's rationale is
[`../../design/storage.md`](../../design/storage.md). Turning a path argument
into a `Storage` is `S3.resolve` ([`./s3.md`](./s3.md)).

Every symbol below is exported from the `boto3_s3` root. Each is also
importable from its own module: `Storage` / `Location` / `StorageCapability`
from `boto3_s3.storage`, `LocalStorage` / `LocalFileGenerator` / `WalkChild` /
`LoopDetector` from `boto3_s3.localstorage`, `S3Storage` from
`boto3_s3.s3storage`, and the stream storages (`IOStorageBase` / `IOStorage` /
`StdioStorage` / `TextIOStorageBase` / `TextIOStorage`) from `boto3_s3.iostorage`.

## Storage

The abstract base every backend subclasses. It has four operations — `scan`
(enumerate), `get_fileinfo` (resolve a single entry), `open` (read or write one
object as a binary stream), `delete` — plus `as_text`, the canonical path-shape
token this location renders as.

**`capabilities` is the only declaration mechanism, and `as_text` is the only
abstract method.** `scan_pages`, `open`, `delete` and `get_fileinfo` all have
base implementations that raise `NotImplementedError` naming the capability
that would have promised them, so a subclass implements exactly what it
declared and nothing more. There is no registration step, no method-presence
probe, and no other way to tell the engine what a backend supports.

```python
class Storage(abc.ABC):
    scheme: ClassVar[str]
    sep: ClassVar[str] = "/"
    capabilities: ClassVar[StorageCapability] = StorageCapability(0)
    scan_options_type: ClassVar[type[ScanOptions]] = ScanOptions
    scan_pages_filters: ClassVar[bool] = False

    @abc.abstractmethod
    def as_text(self) -> str: ...

    def default_scan_options(self) -> ScanOptions: ...
    def scan(
        self,
        options: ScanOptions | None = None,
        *,
        cancel_token: CancelToken | None = None,
    ) -> Iterator[FileInfo]: ...
    def scan_pages(
        self, options: ScanOptions
    ) -> Iterator[Sequence[FileInfo]]: ...
    def open(
        self, key: str, mode: Literal["rb", "wb"], *, size: int | None = None
    ) -> BinaryIO: ...
    def delete(self, info: FileInfo) -> Mapping[str, Any] | None: ...
    def get_fileinfo(
        self, key: str = "", *, on_warning: Callable[[str], None] | None = None
    ) -> FileInfo | None: ...
    def format(self, *, dir_op: bool) -> tuple[str, bool]: ...
    def validate(self) -> None: ...
    def supports(self, needed: StorageCapability) -> bool: ...
    def missing_capabilities(
        self, needed: StorageCapability
    ) -> StorageCapability: ...
    def __str__(self) -> str: ...
```

`scheme` is a display and classification label naming the storage family.
`"s3"` and `"local"` are the built-in pair; every other value marks a
non-built-in backend. It has no annotated default, so a concrete subclass sets
it. Transfer routing does not read it — the planner matches on concrete type
(`S3Storage` / `LocalStorage`, subclasses included), so a subclass of a
built-in keeps the built-in route whatever `scheme` says, and any other
`Storage` takes the `open` route whatever `scheme` says.

`sep` is the separator of this backend's path space as it appears in the roots
`format` returns. It is `"/"` for S3, the streams and custom backends, because
`FileInfo.key` and `FileInfo.compare_key` are `/`-separated by contract
([`./results.md`](./results.md)); `LocalStorage` overrides it with the host
`os.sep`.

`FileInfo.key` is this backend's own address of the entry — an S3 object key,
an absolute local path, or whatever addresses the entry in a custom backend —
and never a URL that names the backend: no scheme such as `s3://` or
`http://` is put in front of the address. Which backend an entry
belongs to is its `FileInfo.storage`. The address itself may hold any
characters, so an S3 key that contains `://` and a Windows path `C:/...` are
keys like any other. For a custom backend this is a contract on its own code:
documented, and not checked.

`capabilities` is the class-level flag set of transfer operations this storage
*kind* implements. The default declares nothing, so a subclass that forgets it
is refused every gated route rather than admitted by accident. A subclass may
narrow or widen an inherited set. Declaring a flag is a promise that the
matching method works; the gates check the declaration, never the
implementation, so a dishonest declaration surfaces as the base method's
`NotImplementedError` part-way through a run instead of as an up-front
rejection. See [Capability gates](#capability-gates) below for the per-route
requirements, and [`StorageCapability`](#storagecapability) for the members.

`scan_options_type` is the `ScanOptions` subclass this backend's `scan_pages`
expects ([`./options.md`](./options.md)). `default_scan_options` builds it, so
an arg-less `scan()` still produces the type the backend requires. A custom
backend that defines its own subclass sets this attribute and overrides
nothing; a backend that takes the base `ScanOptions` sets nothing.

`scan_pages_filters` declares that `scan_pages` already applies
`options.filter` itself. When it is `False` (the default), `scan` applies the
predicate after `scan_pages`, so such a backend need not filter at all; when it
is `True`, filtering is the backend's to get right. Both built-ins set `True`.

### Capability gates

The gates apply to the **one non-built-in side** of a `cp`, `mv` or `sync`. A
pairing of two built-ins (`S3Storage` with `LocalStorage`, or `S3Storage` with
`S3Storage`) is not capability-checked at all, because those routes drive
`s3transfer` off the concrete classes rather than through `Storage.open`. The
S3-only operations — `ls`, `rm`, `mb`, `rb`, `presign`, `website` — accept only
an `S3Storage` and are not part of this seam, so they never consult
`capabilities` either.

A custom backend is one side of a transfer whose other side is an `S3Storage`;
pairing it with a local path, another custom backend or a stream is rejected
with `ValidationError` before any gate runs. So the routes below are the whole
set.

What each declaration buys, per route:

- **Custom source, S3 destination, `cp` / `mv`**: `OPEN_READ`, plus `SCAN` when
  the operation is recursive or `GET_FILEINFO` when it is not, plus `DELETE`
  when the operation is `mv` (a move removes the source it read).
- **S3 source, custom destination, `cp` / `mv`**: `OPEN_WRITE`. A `mv` adds
  nothing here — the source it deletes is the S3 side.
- **Custom source, `sync`**: `SORTABLE_SCAN` and `OPEN_READ`.
- **Custom destination, `sync`**: `SORTABLE_SCAN` and `OPEN_WRITE`, plus
  `DELETE` when the run enables deletes — a truthy `delete_filter`, or a
  `pair_filter`, which judges the orphans too and so asks for the flag even
  when it deletes none ([`./operations/sync.md`](./operations/sync.md)).

Omitting a flag the route needs raises `ValidationError`
([`./exceptions.md`](./exceptions.md)) before any bytes move, with the missing
flag names in the message. The reading lattice is applied first, so declaring
`SORTABLE_SCAN` satisfies a check for `SCAN` or `GET_FILEINFO`.

A capability is not a permission. Whether a particular object is readable,
writable or present right now is decided at execution time and reported per
item — an S3 `403`, a local `EACCES` or `ENOENT` — not by this pre-check. The
one pre-flight exception is the transfer commands' missing-local-source check,
which runs before items flow.

`cp` with a stream storage (an `IOStorageBase`) on either side is diverted to
its stream path before a transfer plan exists, so no capability check runs on
that route. A `mv` onto a stream destination does go through the S3-to-custom
route and is gated on `OPEN_WRITE`, which `IOStorageBase` declares.

### scan(options=None, \*, cancel_token=None)

Yields the entries under this storage as one flat `FileInfo` stream. This is a
concrete wrapper around `scan_pages`, not an override point: it flattens the
per-page producer and overlaps it with a background prefetch worker, so the
next page's I/O runs while the consumer handles the current page. An error
raised by the producer surfaces on the consumer's pull.

`options` defaults to `default_scan_options()`. Anything a backend needs beyond
the base knobs must arrive on its own `ScanOptions` subclass; the built-ins
reject a foreign options type.

`cancel_token` ([`./results.md`](./results.md)) ends the entries at once when
it is cancelled, without raising: pages already fetched are dropped, no further
page pull starts, and one already in flight is not waited for (but under
`read_ahead=False` that pull runs on the calling thread, so it is). The
iteration then simply ends, so a direct caller checks the token to tell a
cancelled scan from a complete listing. Entries already yielded to the consumer
are unaffected.

Closing the scan before its end does not wait for a page pull already in
flight, which can take a full network timeout: the prefetch worker is told to
stop, drops the page it brings back and ends by itself, so `options.filter` can
still run on that page after the close.

Two things happen between the producer and the consumer. Each entry whose
`storage` is still `None` is stamped with this backend, so a `scan_pages`
need not stamp it; this runs ahead of the filter, so a predicate always sees
the producing backend. Then, unless the class declares
`scan_pages_filters`, `options.filter` is applied page by page on the prefetch
worker. A page the predicate empties is not handed to the consumer, but its
pull returns, so a stop or a cancel takes effect between pages even when a
selective filter rejects page after page.

`ScanOptions(read_ahead=False)` ([`./options.md`](./options.md)) drops the
overlap: each page is pulled on the calling thread when the consumer reaches
it, and the stamping, the filter and `on_warning` run there too. The entries and
the cancel point are the same; only the timing and the thread change.

### scan_pages(options)

Yields entries one natural I/O page at a time. This is the method a listing
backend implements and the point to override — including by calling
`super().scan_pages(options)` and transforming its pages, which keeps the
page-ahead overlap that re-implementing `scan` would lose.

A backend that declares `scan_pages_filters` applies `options.filter` here and
returns the pages already filtered: whatever this producer omits is simply
absent downstream. It either wraps its raw pages with
`boto3_s3.storage.sieve_pages` or translates the predicate into a server-side
query. A page the predicate empties should still be yielded, empty, as
`sieve_pages` does: otherwise one pull runs on until the next kept entry, and
a stop or a cancel waits for it. A backend that does not declare it leaves the
filter to `scan`.

`options.recursive` normally walks every transferable entry beneath the
location, all of `FileKind.FILE` with no directory grouping; a backend-specific
source setting may widen that view, as `LocalScanOptions.enumerate_all_entries`
does. A non-recursive scan normally
yields the immediate entries plus one `FileKind.DIRECTORY` entry per
sub-"directory".

`key` is the entry's full identifier in the backend's own address space; its
relative form must be stamped on every entry as `compare_key`
([`./results.md`](./results.md)). Nothing downstream can recover `compare_key`
if the producer does not stamp it.

Ordering is `options.sort`'s business, and only a `SORTABLE_SCAN` backend is
bound by it — see [Scan ordering](#scan-ordering) below.

The base implementation raises `NotImplementedError` naming
`StorageCapability.SCAN`.

### open(key, mode, \*, size=None)

Opens the object at `key` as a binary stream. `"rb"` returns a readable stream;
`"wb"` a writable one whose `close()` flushes any buffered writes, standard
file semantics. Whether a writing backend persists per write or defers to the
flush is its own choice.

`size` is an optional total-length hint. The transfer engine passes the entry's
size on both `"rb"` and `"wb"` opens; a backend may use it to pre-allocate or
to choose a write strategy up front, or ignore it.

What `key` means is backend-specific. `S3Storage.open` takes the object's full
bucket key, `LocalStorage.open` joins its argument under the location, and a
custom backend's `open` receives the entry's `compare_key` — `""` for the
single-entry location — because the default `format` gives a custom side an
empty root.

This is the generic per-object I/O primitive. Built-in S3-to-local transfers
ride `s3transfer` and never call it; it is the path a custom backend and the
stream wrappers transfer through. On that route `cp` / `mv` / `sync` call it
**lazily, when the engine first moves that entry's bytes** — not when the entry
is enumerated or queued — so an entry whose transfer never starts (failed,
cancelled, dry run) is never opened. The returned object is read sequentially
or written strictly in order, and closed when the transfer settles.

The base implementation raises `NotImplementedError` naming
`StorageCapability.OPEN_READ` / `OPEN_WRITE`.

### delete(info)

Removes the entry `info` identifies — the operation behind `rm`, a `mv`
source, and a `sync` destination orphan. `info` is a listing entry from `scan`
or `get_fileinfo`, or one built by hand; the backend locates it by `info.key`
in its own address space.

Returns the backend's delete response, which the operation surfaces under
`OpResult.extra_info["delete"]` when it runs with `capture_response=True`
([`./results.md`](./results.md)), or `None` when there is none. A local unlink
returns `None`; `S3Storage` returns its `DeleteObject` response.

The base implementation raises `NotImplementedError` naming
`StorageCapability.DELETE`.

### get_fileinfo(key="", \*, on_warning=None)

Returns the `FileInfo` for a single entry, or `None` when there is no
transferable entry there. This is the single-entry counterpart to `scan`: a
non-recursive `cp` / `mv` resolves its source with it. The engine runs no
destination existence check through it.

`key` is relative to this storage's location. The default `""` is the location
itself — the single source or destination the storage points at — and a
non-empty `key` an entry beneath it.

`on_warning` is the enumeration warning channel, used by the local backend for
its skip messages and ignored by `S3Storage`.

The outcomes are uniform across backends:

- present — a `FileInfo` whose `compare_key` is the entry's basename (`""`
  for a local directory at the location itself, named with a trailing
  separator; see [`LocalStorage`](#localstorage)), with
  `kind` reflecting what was found (a local directory resolves as a
  `DIRECTORY`-kind entry that a transfer later fails on, matching `aws s3`);
- definitively absent (an S3 `404`, a local `ENOENT` / `ENOTDIR`) — `None`,
  with no warning;
- present but not a transferable regular file (a local special device, FIFO or
  socket, or one that fails the readability probe) — a message to `on_warning`
  and `None`;
- existence cannot be determined (a permission error reaching it, a transport
  or 5xx error) — the error is raised.

So `None` means "no transferable entry here", and the caller decides what that
means: a single source raises its own "does not exist", an existence check
proceeds.

The base implementation raises `NotImplementedError` naming
`StorageCapability.GET_FILEINFO`.

### as_text()

Returns this location's canonical path-shape token — the only abstract method.
It is the inverse of `S3.resolve` for a locatable storage: an `S3Storage`
yields `s3://bucket/key` (a keyless location stays slashless, `s3://bucket`), a
`LocalStorage` its path as given, so `S3.resolve(s.as_text())` round-trips. A
stream endpoint has no location, so its token `"-"` is display-only and does
not round-trip. `__str__` delegates here, so `str(storage)` is the same token.

### format(\*, dir_op)

Returns `(root, use_src_name)` for this side of a transfer plan. `root` is what
item keys are resolved against; `use_src_name`, read from the *destination*
side only, is whether that side adopts the source's name. `dir_op` is the
operation's `recursive` flag.

The base implementation is the rule for a custom backend: `root` is `""`,
because such a backend encapsulates its own location and addresses entries by
their relative `compare_key`, and `use_src_name` is true when `dir_op` is set
or `as_text()` ends in `/`. `S3Storage` and `LocalStorage` override it with
their own held state.

### validate()

Runs deferred strict validation on this location. Construction is permissive,
so an operation — or the CLI at the point where `aws s3` makes the same check —
calls this to reject a malformed location loudly before use. The base
implementation is a concrete no-op; `S3Storage` and `LocalStorage` override it.
Idempotent.

When an operation runs the check, a `Boto3S3Error` raised here that names no
operation is stamped with that operation's name; a direct call leaves
`operation` unset, and an exception outside the hierarchy — a backend's own
`ValueError`, say — propagates untouched ([`exceptions.md`](./exceptions.md)).

### default_scan_options()

Builds this backend's own `ScanOptions` value. The base implementation
constructs `scan_options_type` with all field defaults.

This is the single place a backend seeds the scan **source config** it holds on
its instance — how this particular source is read, set once on the constructor.
`LocalStorage` seeds `follow_symlinks` / `detect_symlink_loops` /
`enumerate_all_entries` / `skip_unreadable`, `S3Storage` seeds `page_size` / `fetch_owner`. The
high-level operations build from this value and overlay only the run-level
knobs, so a storage's configuration reaches every operation, not just an
arg-less `scan()`. `read_ahead` is seeded here too by a backend whose listing
must never run ahead of its own `delete`, and it is the one knob the operations
only narrow: an overlay can turn the overlap off but never back on.

### supports(needed)

Whether this storage declares every capability in `needed`. The reading lattice
is expanded before the test, so a backend declaring `SORTABLE_SCAN` supports
`SCAN`. This is the same test the transfer gates run; an application can call
it directly to check before it starts.

### missing_capabilities(needed)

The subset of `needed` this storage does not declare, empty when nothing is
missing. Lattice-expanded exactly as `supports` is. The rejection message the
gates raise is built from this.

### Scan ordering

`ScanOptions.sort` requests entries in UTF-8 byte order of their `compare_key`
([`./options.md`](./options.md)). **A backend declaring `SORTABLE_SCAN` must
honor `sort=True`; nothing else promises any order.** Within one listing no two
entries share a `compare_key`. Neither promise is checked: `sync`'s pairing, its
deletes included, relies on both ([`./comparator.md`](./comparator.md)).

`sync` is the only operation that sets `sort=True` — its merge-join walks both
listings in ascending key order ([`./comparator.md`](./comparator.md)) — and it
is also the only operation that gates on `SORTABLE_SCAN`. Recursive `cp`, `mv`,
`rm` and `ls` leave `sort` at `False`, so a custom storage consumed by them is
processed in whatever order it yields, and a backend whose sort is expensive
may stream its natural order for those and pay the sort only for `sync`.

The built-ins ignore the flag because they are ordered either way, with
carve-outs worth stating exactly. `LocalStorage` sorts regardless of `sort`:
its walk sorts every directory's children to match `aws s3`, and its
non-recursive one-level scan runs the same sort — but that ordering is the
walker's, so an injected `walker` whose `finalize_children` re-orders or
prunes decides it instead. `S3Storage` relies on `ListObjectsV2`
returning keys in byte order, preserved across pages — but its non-recursive
listing emits each page's common prefixes ahead of that page's objects, which
is `aws s3 ls`'s shape rather than a merged byte order, and S3 Express
directory buckets guarantee no order at all, listed directly or through one of
their access points, which is why `sync` rejects both.

## Location

The path argument type the operation APIs accept.

```python
Location = str | os.PathLike[str] | Storage
```

`S3.resolve` interprets a value of this type ([`./s3.md`](./s3.md)): a
`Storage` instance passes through unchanged, a string starting with `s3://`
becomes an `S3Storage` carrying the `S3`'s client, and anything else — a bare
string or an `os.PathLike` — becomes a `LocalStorage`. Passing a `Storage`
instance is how an application supplies a pre-configured built-in (a tuned
`LocalStorage`, an `S3Storage` with its own client) or a backend of its own;
overriding `resolve` is how it adds a URL scheme.

## StorageCapability

A `Flag` enumeration of the transfer operations a `Storage` *kind* implements.
It is the declarative mirror of the contract methods, checked before a transfer
so that an unsupported pairing fails with a clear message instead of a deep
`NotImplementedError` mid-flight.

```python
class StorageCapability(Flag):
    OPEN_READ = auto()
    OPEN_WRITE = auto()
    GET_FILEINFO = auto()
    SCAN = auto()
    SORTABLE_SCAN = auto()
    DELETE = auto()
```

The members mirror the methods one-to-one, because support genuinely differs
per kind — `S3Storage` reads through `open("rb")` but does not write through
`open("wb")`, and a single-URL backend can read one object without being able
to enumerate anything.

`OPEN_READ` and `OPEN_WRITE` promise `open(key, "rb")` and `open(key, "wb")`
respectively; a backend that implements one mode declares only that one.
`GET_FILEINFO` promises `get_fileinfo(key="", *, on_warning=None)`, in that
form, since the engine calls it with no `key` (the location itself) and with
`on_warning`. `SCAN` promises `scan` / `scan_pages`. `SORTABLE_SCAN` promises
that `scan` yields entries in UTF-8 byte order of their `compare_key` when
`ScanOptions(sort=True)` asks for it. `DELETE` promises `delete(info)`.

The three reading members form a lattice: `SORTABLE_SCAN` implies `SCAN`
implies `GET_FILEINFO`, since ordered enumeration implies enumeration implies
single-entry resolution. A backend need only declare its strongest reading
member. The expansion is applied wherever capabilities are tested — by
`supports`, by `missing_capabilities`, and so by every gate — and never to the
stored `capabilities` value, which reads back exactly as declared.

Which flags each route requires is in
[Capability gates](#capability-gates) above.

## LocalStorage

A local filesystem path as one side of a transfer. The recursive walk itself
lives in a composed [`LocalFileGenerator`](#localfilegenerator), so a custom
traversal is injected with `walker=` rather than by subclassing this class.

```python
class LocalStorage(Storage):
    scheme: ClassVar[str] = "local"
    sep: ClassVar[str] = os.sep
    capabilities: ClassVar[StorageCapability] = (
        StorageCapability.OPEN_READ
        | StorageCapability.OPEN_WRITE
        | StorageCapability.GET_FILEINFO
        | StorageCapability.SCAN
        | StorageCapability.SORTABLE_SCAN
        | StorageCapability.DELETE
    )
    scan_options_type: ClassVar[type[ScanOptions]] = LocalScanOptions
    scan_pages_filters: ClassVar[bool] = True

    def __init__(
        self,
        path: str | os.PathLike[str],
        *,
        walker: LocalFileGenerator | None = None,
        follow_symlinks: bool = True,
        detect_symlink_loops: bool = False,
        enumerate_all_entries: bool = False,
        skip_unreadable: bool = True,
        fsync: bool = False,
        filename_encoding: str | None = None,
    ) -> None: ...
```

`capabilities` is the full set: the local filesystem supports byte I/O both
ways, single-entry stat, a sorted walk, and delete. `sep` is the host-native
separator, the one backend whose `format` roots are not `/`-separated.
`scan_pages_filters` is `True` because the walk applies `options.filter`
itself.

`path` is the location, taken as given; `os.PathLike` is accepted. An empty
string is not a location — `validate` rejects it with `ValidationError`:
Python's own path functions treat `""` as a path that does not exist, while
`os.path.abspath` alone would silently make it the working directory
(`pathlib.Path("")` is `"."` and passes). The AWS CLI reports an empty source
as missing and fails on an empty directory destination, but reads an empty
destination of a single download as the working directory; the `boto3-s3`
command passes `"."` for that one case, and a library caller says `"."`. It is
absolutized once, at construction, against the then-current working directory.
Every scan, `get_fileinfo`, `open` and transfer plan anchors on that absolute
form, so a relative `path` keeps meaning the same directory if the process
later changes directory, and `FileInfo.key` always comes out absolute.

`walker` replaces the default `LocalFileGenerator` with an application's
subclass. The walker is stateless across a walk, so one instance may be shared
by several `LocalStorage` instances.

`follow_symlinks`, `detect_symlink_loops`, `enumerate_all_entries` and
`skip_unreadable` are this source's scan configuration. They are held on the
instance and seeded into every scan through `default_scan_options`, so an
operation inherits them without being passed them; their per-entry meanings are
on `LocalScanOptions` ([`./options.md`](./options.md)). `get_fileinfo` reads
`follow_symlinks` and `skip_unreadable` only — the enumeration and loop settings
shape a walk and do not apply to resolving one entry. It looks the location itself up in the AWS CLI's form: a path typed
with a trailing `os.sep` (`\` on Windows, where `/` does not count) is looked
up with one, so a file so named is absent, and a directory is named with one —
its `key` ends in `/` and its `compare_key` is `""`. Its skip warnings name it
the AWS CLI's way too: with the separator when symlinks are followed
(`Skipping file /data/d/. ...`), without it when they are not.

`fsync` is a destination-side durability knob, default off to match `aws s3`.
When set, a `mv` whose download lands in this storage flushes the file to disk
before the S3 source is deleted, and on POSIX its parent directory as well — a
directory has no fsyncable handle on Windows, where the file flush alone is the
durability step. The transfer engine reads it off the destination side and only
on the `mv` download route.

`filename_encoding` names the encoding of local file names on POSIX. `None`,
the default, is Python's own choice — the file system encoding
(`sys.getfilesystemencoding()`), which depends on the Python version, the
locale and UTF-8 mode — and converts nothing. With a name, every local name
the storage holds is *text* in that encoding: `path` and `abspath`, the `key`
and `compare_key` of each entry it lists, the `key` that `open`,
`get_fileinfo` and `delete` take, and the paths its warnings and errors name
are the name's bytes decoded with it (`surrogateescape` for bytes it cannot
decode), and the OS gets that text encoded with it. A walk sorts by the text,
so the order is S3's key order of the names the text becomes. Nothing is
converted when the name is the file system encoding itself. A character the
encoding cannot represent names no file: `exists()` is `False`, and an
operation on it fails like Python's own call does for a character its file
system encoding cannot represent (`ValidationError`, or the item's failure in
a transfer). A listed name whose text encodes back to other bytes - an
encoding that reads several byte sequences as one character, as cp932 does -
would address another file, so the walk skips it with a warning. On Windows
the OS names files in Unicode and the setting has no
effect. An unknown codec raises `InvalidValueError` from the constructor.

`path`, `abspath`, `fsync`, `walker` and `filename_encoding` are read-only
properties exposing the constructor input, the construction-time absolute
form, the durability knob, the walk strategy and the filename encoding
respectively.

### os_path(path) / text_path(path)

Convert a local path between this storage's text form and the form Python's
`os` functions take and return. `os_path` takes a path as the storage reports
it — `abspath`, a `FileInfo.key` in either separator — and returns the string
to hand to `os.stat`, `open` and the like, so they reach the file the text
names; `text_path` is the reverse, for a name from `os.listdir` or
`os.getcwd`. Without a converting `filename_encoding` both return the path
unchanged. `os_path` raises `UnicodeEncodeError` (a `ValueError`) for a
character the encoding cannot represent.

### exists()

Whether the location exists, asked the way the AWS CLI's pre-check asks:
`os.path.exists` on the path as typed, anchored at the construction-time
working directory like `abspath` but without `abspath`'s lexical
normalization. The two differ once `..` follows a symlinked directory —
`lsub/../x` is `sub/x` to the kernel and `<cwd>/x` to `abspath` — and the AWS
CLI admits such a source up front and lets its generator warn "File does not
exist." (exit code 2) for the lexical form; the operations' source existence
check asks this method so they admit the same, and the walk or `get_fileinfo`
then answers for the lexical form. Windows has no such gap — it folds `..` out
of a path before the filesystem sees it, so the typed path is already the
lexical one — and there the AWS CLI refuses that source as missing up front,
as this does. An empty path does not exist.

### ensure_directory()

Creates the location as a directory unless `exists()` already finds it, the
way the AWS CLI prepares a directory destination: a bare `os.makedirs` on the
same typed, construction-anchored path `exists()` tests, not on `abspath`. The
recursive `cp` / `mv` and `sync` call it for a local destination before
anything is enumerated. The typed path keeps what `abspath` folds away — a
trailing separator, a `..` — and each of these comes out as it does on the
AWS CLI:

- an existing file written without a trailing separator exists, so nothing is
  created and the transfer fails per item; written `out/` it does not exist as
  typed, and the creation fails (`[Errno 17] File exists`; on macOS
  `[Errno 20] Not a directory`);
- `..` after a component that does not exist creates that component on the
  way (`missing/../out` leaves `missing/` behind) and then fails if the result
  already exists; after a component that is a file it fails (`[Errno 20]`);
- `..` after a symlinked directory names the link target's parent: a
  destination the kernel finds there is not created lexically, so a `sync`
  warns "File does not exist." for the lexical directory (exit code 2), and
  one the kernel does not find is created where the kernel resolves it.

The two `..` cases are POSIX's. Windows folds `..` out of a path before the
filesystem sees it, so there the typed path differs from `abspath` by the
trailing separator alone (measured: `missing\..\out` over an existing `out`
exists, and nothing is created).

An `OSError` propagates; the operations translate it.

### relative_path(filename, start=os.path.curdir)

A static method rendering a local path relative to `start` in the form `aws`
prints in transfer result lines and warnings: the directory part is
relativized and the basename joined back on, so an in-tree path always carries
a directory prefix (`./a.txt`, `../x/a.txt`). Where no relative path exists —
different Windows drives — the absolute path is returned rather than raising.

### scan_pages(options)

Yields entries under the location, paged on directory-read boundaries. Requires
a `LocalScanOptions`; a foreign `ScanOptions` raises `TypeError` rather than
silently walking with defaults. The passed options are copied with this storage
set as the producing backend before the walk starts, so entries are stamped
with it whatever the caller left there.

A recursive scan drives the walker's `list_file_pages`. Pages fall on directory
boundaries: a directory's sorted files accumulated so far are handed off just
before each descent into a sub-directory, so one `os.scandir` produces one page
per descent boundary — several for a directory with interleaved
sub-directories — and a page never spans two directory reads.

A non-recursive scan yields one level as a single page, in the same sort order,
with sub-directories surfacing as `DIRECTORY`-kind entries whose key ends in
`/` rather than being descended. A non-directory location is the single-entry
case, stat'd honoring the passed options' `follow_symlinks` and
`skip_unreadable` with `compare_key` set to the basename.

Under `enumerate_all_entries` both forms lead with the scanned path's own
record, whose `compare_key` is `""`; the recursive form then walks, the
non-recursive form emits the immediate entries without descending.

`FileInfo.key` is the absolute path with `os.sep` folded to `/`, and
`compare_key` is relative to the directory being enumerated. Every entry
carries the `stat_result` it was classified from and its `is_symlink` flag
([`./results.md`](./results.md)).

### walk_local(\*, on_warning=None)

Yields every file under the location recursively, as a flat stream, in the
walker's byte order. A thin wrapper over `self.walker.list_files` anchored at
the absolutized path with a trailing separator. It reads the storage's held
scan configuration through `default_scan_options` and overlays `on_warning`
per call. This is the raw walk: `ScanOptions.filter` is not applied, since no
options object is taken.

### default_scan_options()

Returns a `LocalScanOptions` seeded with the constructor's `follow_symlinks`,
`detect_symlink_loops`, `enumerate_all_entries` and `skip_unreadable`.

### open(key, mode, \*, size=None)

Opens `key` resolved against the absolutized location. `key=""` is the location
itself. `"wb"` creates missing parent directories first and writes **in place**
— no temporary file and rename, so an aborted write leaves a partial file. (The
built-in S3-to-local download route is atomic on failure through `s3transfer`'s
own temporary file; this method is the plain building block.) `size` is unused.

`key` is joined under the location with `os.path.join`, so a `..` or absolute
`key` deliberately resolves outside it: the caller owns both the location and
the key here, so there is no trust boundary to confine. The one untrusted case
— a remote S3 key steering a recursive download's local target — is guarded
separately, where the key arrives from the bucket.

Raises: `NotFoundError`, `AccessDeniedError` or `TransportError`
([`./exceptions.md`](./exceptions.md)), translated from the underlying
`OSError`. Errors raised later while reading or writing the returned file
object are the plain `OSError`s of an ordinary file.

### delete(info)

Unlinks the file at `info.key`, which for this backend is an absolute local
path. Returns `None` — there is no backend response to report. Raises the
translated `NotFoundError` / `AccessDeniedError` / `TransportError`.

### get_fileinfo(key="", \*, on_warning=None)

Stats a single path, anchored at the absolutized location and joined with `key`
for a child, following the same deliberate `..` / absolute-key resolution as
`open`. `FileInfo.key` is absolute and `compare_key` is its basename — for the
location itself, in the AWS CLI's form described under the constructor (a
directory's `key` ends in `/` and its `compare_key` is `""`). Whether a
symlink is followed, and whether an unreadable file is skipped, is the
storage's own `follow_symlinks` and `skip_unreadable`, not a parameter.

One `os.stat` is taken and reused for the size, the mtime, the special-file
check and the returned `stat_result`, so the checks and the stored snapshot
cannot disagree.

Returns `None` for a definitively absent path (`ENOENT` / `ENOTDIR`, which
includes a broken symlink when following), for a symlink when
`follow_symlinks=False`, and — after warning through `on_warning` — for a
special or unreadable file or directory; under `skip_unreadable=False` an
unreadable file is returned and fails where it is read. A directory is returned with `FileKind.DIRECTORY`
and no type check, and fails later at open the way `aws s3` fails. A stat error
that is not absence is raised, translated, with `operation` unset for the
operation layer to fill and the path as `key`.

### as_text() / format(\*, dir_op)

`as_text` returns the constructor path verbatim, unmodified, because the
trailing-separator rule reads that raw token.

`format` returns the construction-time absolute path as the root, so the plan
and the walk agree even if the process changed directory since. An existing
directory, a `dir_op`, or a user-typed trailing `os.sep` each mean directory
semantics: the root gains a trailing `os.sep` and `use_src_name` is `True`.
Otherwise the bare absolute path is returned with `use_src_name` `False`.

## S3Storage

An `s3://bucket/prefix` location together with the boto3 S3 client used to
reach it.

```python
class S3Storage(Storage):
    scheme: ClassVar[str] = "s3"
    capabilities: ClassVar[StorageCapability] = (
        StorageCapability.GET_FILEINFO
        | StorageCapability.SCAN
        | StorageCapability.SORTABLE_SCAN
        | StorageCapability.OPEN_READ
        | StorageCapability.DELETE
    )
    scan_options_type: ClassVar[type[ScanOptions]] = S3ScanOptions
    scan_pages_filters: ClassVar[bool] = True

    def __init__(
        self,
        uri: str | os.PathLike[str],
        *,
        client: S3Client | None = None,
        page_size: int | None = None,
        fetch_owner: bool = False,
    ) -> None: ...
```

`capabilities` omits `OPEN_WRITE`: S3 resolves a single object with
`HeadObject`, enumerates with `ListObjectsV2`, reads with `GetObject` and
deletes with `DeleteObject`, but every S3 *write* on the transfer lanes rides
`s3transfer` rather than a writable stream. `scan_pages_filters` is `True`
because `scan_pages` sieves each page itself.

Beside the `Storage` interface, this class carries the S3-only building blocks:
`list_buckets` for the service root, and `get_file` / `put_file`, which move one
whole local file in a single request without the transfer engine. They are not
part of the `Storage` contract and no capability flag describes them.

**`uri` is the identification contract.** The constructor stores the argument
text, prepending `s3://` when it is absent, and that stored string is what the
`uri` property returns and what `validate` inspects. The `s3://` scheme is
therefore optional here — `S3Storage("bucket/key")` reads exactly as
`S3Storage("s3://bucket/key")` — a deliberate library leniency that `S3.resolve`
does not share, since `resolve` must still route a bare `bucket/key` to local.
The stored text is split once into `bucket` and `key`, which are the properties
every operation reads and from which `as_text`, `normalized_uri`,
`same_path_as` and `format` are derived — together with the one character the
split found between them (below). So `uri` is the input as accepted, scheme filled in, while `as_text()`
is the canonical rebuilt token; they differ when the input carried a trailing
slash on a keyless bucket or on the service root. An Outposts access point ARN
whose key follows a `:` rather than a `/` — a spelling the AWS CLI's pattern
accepts — keeps its colon in all of these, as the AWS CLI's own output does.

An empty bucket part — a bare `"s3://"` — is the service root: `list_buckets`
lists the account's buckets there, while object listing or a transfer needs a
bucket. A key with no bucket (`"s3:///k"`) is rejected by `validate`, not by
the constructor.

The bucket part may be an access point ARN, plain or Outposts, which is kept
whole and passed as the `Bucket` parameter. S3 Object Lambda and Outposts
*bucket* ARNs are rejected by `validate`, the way `aws s3` rejects them.

`client` is the boto3 S3 client. When omitted, a default `boto3.client("s3")`
is built lazily on first use, owned by this instance and released by `close`.
The region is not derived from the URL; for a specific region, endpoint or
profile, pass a pre-built client.

`page_size` and `fetch_owner` are this source's listing configuration, held on
the instance and seeded into every scan through `default_scan_options`.
`page_size` sets the `ListObjectsV2` page size, and the default `None` sends no
`MaxKeys` at all, leaving the server to page at its own default.
`fetch_owner` populates each entry's owner.

`uri`, `bucket` and `key` are read-only properties; `key` may be empty.

Thread safety: a built or supplied client is safe to share across threads for
operation calls. Client *construction* is not, and is deliberately not locked
here. For concurrent use, build the client on the caller side and pass it in
rather than relying on the lazy default.

### same_path(src, dest)

A static method: whether `mv src dest` would move an object onto itself, for
two `s3://` URI strings the caller guarantees are an S3-to-S3 pair.

`True` when the two strings are equal, or when `dest` ends in `/` and joining
`basename(src)` onto it reproduces `src` exactly. `False` otherwise. The join
and basename are `os.path`'s, deliberately: those host semantics are the
contract, which is what makes the check behave identically to `aws s3`,
`ntpath`'s drive-relative reset included.

The rule is applied to recursive moves too, so `mv --recursive s3://b/p
s3://b/` is rejected even though no individual key would map onto itself. That
is a faithful false positive, matching `aws s3`.

### same_key(src, dest)

A static method: whether two `s3://` URI strings name the same *key*, ignoring
buckets. Each side is stripped of its scheme and split into bucket and key,
then the two key parts are compared with the `same_path` rule anchored at `/`
— each key is compared as `/{key}`. A keyless destination therefore matches any
source whose key is its own basename. This gates `mv`'s resolve-and-validate
work and its access point warning.

### same_path_as(dest)

The instance form of `same_path`: `True` when `same_path` holds over the two
`normalized_uri()` strings, or when the buckets are equal **and** their keys
satisfy the `same_path` rule anchored at `/` (with equal buckets the URI prefix
is inert, and the `/`-anchoring preserves `os.path`'s semantics exactly). The two agree except for one object spelled two
ways — an Outposts access point key set off with `:` on one side and `/` on the
other, or typed straight after an access point name the pattern cuts short
(`accesspoint/my_ap` on one side, `accesspoint/my/_ap` on the other) — which the
AWS CLI's string comparison takes for two objects, letting the move run onto
itself; here it is a self-move like any other.

### split_bucket_key(path) / strip_scheme(path) / normalize_s3_uri(path)

Static string helpers over the S3 path grammar, with no client and no I/O.

`split_bucket_key` splits a scheme-less path into `(bucket, key)`. Access point
ARNs, plain and Outposts, are recognized first so an ARN whose name contains
`/` stays whole in `bucket`; otherwise the split is on the first `/`. Nothing
is validated and either part may be empty.

`strip_scheme` drops a leading `s3://` if present and returns the rest
unchanged otherwise. Composed with `split_bucket_key` it reproduces the AWS
CLI's whole bucket/key splitter, which is how `same_key` uses it.

`normalize_s3_uri` applies the keyless-bucket normalization with the scheme
kept: `s3://bucket`, including a keyless access point ARN, reads as the bucket
root `s3://bucket/`. A bare `s3://` is returned as is, and so is any string
that does not start with `s3://`. It is for raw strings; with an instance at
hand, `normalized_uri` derives the same form from held state, except that it
reads the service root as `s3:///` however it was typed.

### normalized_uri()

The keyless-normalized `s3://` URI derived from the held state with no string
round-trip: a keyless bucket reads as `s3://bucket/`, and the bare service root,
`s3://` or `s3:///`, as `s3:///`. Past the service root it equals
`normalize_s3_uri(uri)`: the separator between the bucket and the key is the
one the location was typed with — `/`, `:` after an Outposts access point, or
none where the AWS CLI's pattern cuts an access point name short
(`accesspoint/my_ap` — not a valid name; the pattern stops at `my` and `_ap` is
the key). This is the form `mv`'s same-path error message shows.

### as_text() / format(\*, dir_op)

`as_text` rebuilds `s3://bucket/key` from the held bucket and key rather than
echoing the constructor input, so a keyless location normalizes to a slashless
`s3://bucket` and the service root to `s3://`.

`format` returns the scheme-less `bucket/key` as the root — `normalized_uri()`
without its scheme — with the same keyless-bucket normalization (`s3://bucket`
formats as `bucket/`, and the bare service root as `/`). A `dir_op` root is
`/`-terminated and `use_src_name` is `True`; otherwise `use_src_name` is
whether the root already ends in `/`.

### validate()

Rejects the malformed forms deferred from construction, raising
`ValidationError` ([`./exceptions.md`](./exceptions.md)) for an S3 Object
Lambda ARN, an Outposts *bucket* ARN, or a key with no bucket. The library
calls it before an operation and the CLI at the point where `aws s3` makes the
same check, so a malformed location fails loudly instead of reaching the API as
a cryptic botocore error. Idempotent.

Each rejection carries what identifies the offending location. The two ARN
forms report the whole ARN as `bucket` and leave `key` unset — the whole ARN,
not this storage's `bucket`, which holds only the part before the first `/`
for an ARN family the splitters do not recognize. The bucket-less form
reports the orphaned key as `key`. `operation` is stamped by the operation that
ran the check and stays unset on a direct call.

### get_client()

Returns the boto3 S3 client, building a default one lazily when none was
supplied. Memoized: the first call builds or returns the client and every later
call returns the same instance. Deliberately not guarded by a lock.

Raises: `InvalidConfigError` for a set-but-unusable profile, partial
credentials or a malformed environment endpoint, and on every call for a
client, built or supplied, whose CA bundle setting is empty or
whitespace-only, and for a supplied client also while `AWS_CA_BUNDLE` is set
but empty or whitespace-only (rather than letting requests run with TLS
verification off - see [`InvalidConfigError`](./exceptions.md#invalidconfigerror)); any
other failure of the default build is translated into the library taxonomy
([`./exceptions.md`](./exceptions.md)); a raw botocore error never escapes.
Missing credentials and an unset region do not fail the build: missing
credentials fail the client's first request instead, and an unset region falls
back to botocore's default for S3.

### close()

Closes the lazily-built default client if this instance owns one, and clears
it. A caller-supplied client is left alone.

### default_scan_options()

Returns an `S3ScanOptions` seeded with the constructor's `page_size` and
`fetch_owner`.

### scan_pages(options)

Yields one `list[S3FileInfo]` per `ListObjectsV2` page. Requires an
`S3ScanOptions`; a foreign `ScanOptions` raises `TypeError`.

A `LastModified` the host's local zone cannot represent is listed with its UTC
value, where the AWS CLI's conversion of every timestamp it reads to local
time ends the run. (`LocalStorage` reads a file's mtime in UTC the same way;
only an mtime UTC cannot represent either keeps the file with a warning and
`EPOCH_TIME`, as the AWS CLI does.)

This is object listing only — the openable-entity enumeration `scan` promises.
A recursive scan omits `Delimiter` and yields every object as a `FILE` entry; a
non-recursive scan sends `Delimiter='/'` and additionally emits one
`DIRECTORY`-kind entry per sub-"directory", ahead of that page's objects.
`FileInfo.key` is the full S3 key, or the prefix for a directory entry, and
`compare_key` is that key with the listing's `Prefix` removed.

`options.prefix` overrides the storage's own key as the listing anchor, driving
both the `Prefix` sent and the `compare_key` relativization, so a transfer
lists through the storage instance it was handed rather than rebuilding one.
`options.fetch_owner` sends `FetchOwner=True`. `options.request_payer`, when
set, is forwarded. `options.page_size` becomes the paginator's page size.

`options.filter` is applied here: the raw pages are sieved client-side before
being yielded, and a page the predicate empties is yielded empty, so the scan
can stop between pages. This is also the override seam — filter or enrich each page, then defer
to `super().scan_pages(options)` — and the work runs on `scan`'s prefetch
worker.

The bare service root is not an object container: reaching object listing with
an empty bucket fails with botocore's `Invalid bucket name` validation,
matching `aws s3 cp` / `rm` / `sync` against `s3://`. Use `list_buckets`
instead.

Raises: botocore errors from the fetch are translated into the library taxonomy
([`./exceptions.md`](./exceptions.md)) and surface on the consumer's pull.

### list_buckets(\*, name_prefix=None, region=None)

Lists the account's buckets as `BUCKET`-kind `FileInfo`, each entry's `key` and
`compare_key` being the bucket name and its `mtime` the creation date. This is
the S3-only counterpart to `scan_pages`, kept separate because a bucket is a
container rather than an openable entity, so no transfer scan ever yields one.
`S3.ls` dispatches here at the service root.

`name_prefix` and `region` map to `ListBuckets`'s `Prefix` and `BucketRegion`,
omitted when falsy. The page size is the storage's own `page_size`.

Requesting either filter on a botocore whose `ListBuckets` model lacks the
matching input member raises `ValidationError` before any request (see
[`../compatibility.md`](../compatibility.md)), so a filtered listing either
filters or fails. An unfiltered listing needs neither member: below the
botocore version that added the `ListBuckets` paginator it is issued as a
single unpaginated `ListBuckets` call. Errors surface on the consumer's pull.

### open(key, mode, \*, size=None)

Opens the object at `key` — the object's **full** bucket key, exactly what its
`FileInfo.key` carries and what `delete` addresses — and implements `"rb"`
only.

`"rb"` performs a `GetObject` and returns botocore's streaming response body: a
read-only, forward-only stream with no `seek`, supporting the context-manager,
`read` and `close` protocol. It is a read convenience for building blocks over
S3, chiefly a content-based `sync` filter that must read an object's bytes
([`../library/sync-content.md`](../library/sync-content.md)). `size` is unused.

`request_payer` and an SSE-C key are not on the generic `open` signature, so a
requester-pays or SSE-C object must be read through the client directly.

`"wb"` raises `NotImplementedError`. Every S3 write on the transfer lanes rides
`s3transfer` — the built-in routes, the S3 side of an open-route transfer, and
the stream path alike — so the multipart upload a writable stream would need has
no caller. `put_file` writes outside those lanes, but as a whole-file
single-request `PutObject`, not a stream, so it is no caller for this either.

Raises: errors from the `GetObject` itself (a missing key, denied access) are
translated into the library taxonomy. An error raised *later* while reading the
streamed body — a read timeout, a broken stream — surfaces as botocore's,
untranslated, exactly as `LocalStorage.open`'s file object surfaces its read
errors.

### delete(info, \*, request_payer=None)

Deletes one object with a single blind `DeleteObject` call: no listing and no
`HeadObject`, so deleting a key that does not exist succeeds, matching `aws s3
rm`'s single-key path. The object is `info.key`, a full bucket key.

`request_payer` is an S3-specific keyword added on top of the cross-backend
`Storage.delete` signature.

Returns the `DeleteObject` response. `rm`'s blind single-key path surfaces it
under `extra_info["delete"]` when `capture_response` is set. `mv`'s source
delete goes through this method too, its response captured the same way. The
batched `rm` / `sync` lanes, `rm`'s single key on the CRT engine and the
copy-props rollback send their own deletes.

### get_fileinfo(key="", \*, on_warning=None)

Performs a `HeadObject` on a single key. `key=""` heads the storage's own key;
a non-empty `key` is joined beneath it with a `/` boundary inserted only when
the prefix does not already end in one, so a keyless or trailing-`/` prefix
needs none and a bare `prefix` still yields `prefix/key`.

The returned `S3FileInfo` carries the full `HeadObject` response as `head`, and
its `compare_key` is the key's basename.

`on_warning` does not apply to S3 and is ignored.

Raises: a `404` returns `None` rather than raising. Any other error — `403`,
transport, 5xx — is raised translated, because existence could not be
determined, with `operation` unset like every storage-level call's. A
`LastModified` the host's local zone cannot represent is returned with its
UTC value, as `scan_pages` lists it. This is the generic HEAD; the
SSE-C-aware single-source HEAD lives in the transfer engine, which reads the
stamp the same way.

### get_file(path, \*, key="")

Downloads one object onto the local file `path` with a single `GetObject`, and
returns its `S3FileInfo`.

This is the single-request lane, outside the transfer engine: one S3 call, on
the calling thread, with no s3transfer futures or thread pool and **no
pre-transfer `HeadObject`** — the probe that makes one download through `S3.cp`
cost two requests. It is the round-trip building block for the small objects an
application reads and rewrites constantly, not a fast path inside `cp`, which is
unchanged. The multipart threshold is never consulted: one `GetObject` streams
the object whatever its size, so multipart, parallelism and resumption remain
`S3.cp`'s ([`../library/transfer-options.md`](../library/transfer-options.md)).

`key` addresses the object exactly as `get_fileinfo`'s does: `""` is the
storage's own key, and a non-empty `key` joins beneath it with a `/` boundary
inserted only when the prefix does not already end in one.

The local write is **atomic**. The body streams into a sibling temp file in the
destination's own directory and `os.replace` commits it — the safety property
s3transfer's own download lane has — so:

- a failed or truncated download leaves the previous destination byte-for-byte
  intact, and no temp file behind — an interruption included;
- a concurrent reader sees either the whole old file or the whole new one;
- a **symlink** at the final path component is replaced, never followed into its
  target;
- an existing **regular** destination's permission bits (not setuid, setgid or
  sticky) are carried onto the
  replacement, since the swap lands a new inode — this lane's own addition, not
  something s3transfer does; a destination that did not exist gets the bits a
  plain `open(…, "wb")` would give it (the temp file is created with mode
  `0o666`, so the umask decides). Windows cannot replace a read-only
  destination: the call fails with `AccessDeniedError` and leaves it as it was;
- missing parent directories are created.

Nothing stamps the local file's mtime: that is the transfer lanes' behavior,
matching the AWS CLI, and here the caller holds the returned info and decides.
The returned `S3FileInfo` is shaped like `get_fileinfo`'s — the full key,
`ContentLength` as `size`, `LastModified` as `mtime`, the ETag as returned, the
storage class, the key's basename as `compare_key` — and carries the whole
`GetObject` response minus its transport metadata and its body under `head`.

Raises: everything in the library taxonomy
([`./exceptions.md`](./exceptions.md)), with each family attributed to its own
side. The `GetObject` and the reads of its streamed body translate as botocore
errors and carry `bucket` / `key`: a missing object is `NotFoundError` (unlike
`get_fileinfo`, a download of an absent object is a failure, not a `None`),
denied access `AccessDeniedError`, and a stream that breaks mid-body — a reset
connection, a read timeout, a body that ends short of its `Content-Length` —
`TransportError`. The local filesystem failures — the temp file, the writes, the
replace — translate as local errors, naming the local path in `key` with
`bucket` unset.

### put_file(path, \*, key="")

Uploads the local file `path` to one object with a single `PutObject`, and
returns its `S3FileInfo`.

The upload half of the same lane: one S3 call, no transfer engine. The opened
file is handed to botocore as the request `Body`, which streams it — and, being
seekable, can re-send it from the start on a retry — so the object never passes
through memory as one buffer. The multipart threshold is not consulted: one
`PutObject` carries the file whatever its size, and a file too large for a
single PUT fails with S3's own error rather than being split. Use `S3.cp` for
multipart, parallelism or resumption.

No `ContentType` is sent and no MIME guessing happens: guessing an upload's type
from its name is the transfer lanes' behavior, matching the AWS CLI
(`guess_mime_type`), not this lane's. Shape the object through `S3.cp`'s
transfer options, or call `put_object` on the client directly.

`key` addresses the object exactly as `get_fileinfo`'s does. The returned
`S3FileInfo` carries the full key, the local file's size (taken from the open
handle, so it describes what was actually sent), the response's ETag as returned,
the key's basename as `compare_key`, and the whole `PutObject` response minus
its transport metadata under `head`; `mtime` stays unset, the response carrying
none.

Raises: opening or stat'ing the local file translates as a local error — a
missing file is `NotFoundError`, an unreadable one `AccessDeniedError`, naming
the local path in `key` with `bucket` unset — and no request is made. A FIFO,
a socket or a device is refused the same way, before it is opened, with
`ValidationError`, as the transfer routes skip such a source: it is not a
regular file whose size says how long its content is, and a FIFO or a socket
cannot be rewound for a retry either. The
`PutObject` itself translates as a botocore error carrying `bucket` / `key`,
including a failure botocore hits while reading the body mid-request, which it
reports as one of its own.

## IOStorageBase

The base of the stream storages: one stream presented as a `Storage`, a single
`open`-able endpoint rather than a container. `IOStorage`, `StdioStorage` and
`TextIOStorageBase` derive from it; derive from it yourself for a binary stream
endpoint of your own.

```python
class IOStorageBase(Storage):
    scheme: ClassVar[str] = "stream"
    capabilities: ClassVar[StorageCapability] = (
        StorageCapability.OPEN_READ | StorageCapability.OPEN_WRITE
    )

    @abstractmethod
    def open(self, key: str, mode: Literal["rb", "wb"], *, size: int | None = None) -> BinaryIO: ...
```

`capabilities` is just the `OPEN_*` pair: a stream supports byte I/O in both
directions, chosen per `open` call, with no listing and no deletion. `open` is
abstract, so a subclass that does not implement it cannot be instantiated.

`open` returns the bytes the transfer reads (`"rb"`, an upload) or writes
(`"wb"`, a download). `key` and `size` carry nothing for a single endpoint —
what an operation passes differs — so an implementation ignores them. The
transfer closes what `open` returns once the item settles, as for any
[`Storage.open`](#openkey-mode--sizenone): a resource `open` acquires for the
transfer is released that way, and a stream that must outlive the transfer
goes back behind a view whose `close` only flushes, as `IOStorage` returns the
caller's.

When `open` runs depends on the direction:

- **A download** (`cp` or `mv`) calls it when the first byte arrives, through
  a writer that offers only `write`: the stream is written in order, from
  where it stands, on either engine, and a download that ends before its first
  byte — a missing object, a cancel, a dry run — never calls it. An empty
  object's successful download calls it as the download commits. A large
  object's parts are still fetched in parallel; one that arrives early waits
  in memory until the ones before it are written.
- **An upload** (`cp` only — a stream is never a `mv` source) calls it as the
  run starts, before any request, as the AWS CLI opens standard input. An
  exception it raises stops the run there: one of the library's own is raised
  as it is, and any other as a [`Boto3S3Error`](./exceptions.md#boto3s3error)
  with it as `__cause__`; no item is recorded. An interrupt
  (`KeyboardInterrupt`, `SystemExit`) passes as it is. What it returns reaches the
  transfer engines as it is: one that offers `seek` / `tell` and answers
  `seekable()` with `True` is read at offsets on the classic engine and has its
  length probed through them on the CRT engine, so it must honour them — a
  pipe does not; one that offers only `read` is read in order. If the run
  fails before the transfer starts, `cp` closes what `open` returned.

Of the four contract operations only `open` is implemented. `get_fileinfo` and
`delete` keep `Storage`'s base implementations and raise `NotImplementedError`
when called; `scan` is a generator, so the same error from `scan_pages`
surfaces on its first pull rather than at the call.

Where a stream may appear is enforced by the operations, not by capabilities:
it is a side of a non-recursive `cp`, or the destination of a non-recursive
`mv`; it is never a `mv` source, never a recursive `mv` destination, never both
sides at once, and never an `ls` or `rm` target. `S3.cp` and `S3.mv` raise
`ValidationError` for their cases ([`./operations/cp.md`](./operations/cp.md),
[`./operations/mv.md`](./operations/mv.md)), and `S3.ls` and `S3.rm`, which
take only an S3 location, for theirs.

What the stream raises fails the item: a `Boto3S3Error` is recorded as it is,
any other exception becomes a `Boto3S3Error` with the original on `__cause__`,
and an interrupt cancels the item and reaches the caller. Where the SDK reads
the stream itself (the classic engine hands a seekable binary stream to the SDK
as the request body), a failure there takes the SDK's category instead, with
the original further down the exception chain.

### as_text()

Returns `"-"`. A stream has no location, so this token is for display and error
messages only and is not round-trippable through `S3.resolve`. The default
`Storage.format` reads it: `"-"` has no trailing `/`, so a single move onto a
stream keeps its key.

## IOStorage

A binary stream the caller hands over, as a stream endpoint.

```python
class IOStorage(IOStorageBase):
    def __init__(self, stream: SupportsRead[bytes] | SupportsWrite[bytes]) -> None: ...
```

`stream` is the caller's binary file-like object: anything with a `read` for
an upload or a `write` for a download (typeshed's `SupportsRead` /
`SupportsWrite`), so a wrapper exposing only one of them is accepted. A text
stream goes through [`TextIOStorage`](#textiostorage) instead. One whose class
makes it text — an `io.TextIOBase`, such as `io.StringIO`, a text-mode file or
`sys.stdout` — raises `ValidationError` from the constructor; no other stream
is checked, a text-mode `tempfile.NamedTemporaryFile` or
`SpooledTemporaryFile` (on Windows, `TemporaryFile` too) or a `codecs` stream
(none derives from an `io` class) included. Passing the wrong kind is passing the wrong type, whose
outcome is not specified: a classic upload of such a text stream can stop
responding.

The stream is used as it is, behind a close-suppressing view — except a source
that cannot be positioned (a pipe, a socket, a console: `seekable()` answers
False, or `os.fstat` reports its descriptor as a FIFO, character device or
socket, which a Windows pipe is even though it claims to seek), which an upload
reads through a view that offers nothing but `read`, so both transfer engines
take their buffered path instead of probing it with `seek` / `tell`. A
download writes the stream in order from where it stands, whatever its kind
(an append-mode file, a pipe, a `gzip` writer included), as
[`IOStorageBase`](#iostoragebase) describes.

**The caller's stream is never closed by this class.** The transfer closes
every file object `open` returns; each view here absorbs that close into a
flush of the wrapped stream at most. Lifecycle stays the caller's, and so does
rewinding after a download, which leaves the stream at the end of what it
wrote.

The class relies on the stream keeping the `io` module's contract and does not
check it: `read` returns bytes and an empty value at the end, `write` takes
them, and `seekable()`, where present, answers `True` or `False`. A stream that
breaks it is not supported — one whose `seekable()` raises, such as a `tarfile`
member read in stream mode (`"r|"`), fails its transfer.

### open(key, mode, \*, size=None)

Returns the wrapped stream as a binary stream, behind one of the views above.
`key` and `size` are ignored. `"rb"` yields a reader over the stream, `"wb"` a
writer into it.

## StdioStorage

The process's own standard streams as a `Storage` — `sys.stdin` to read,
`sys.stdout` to write. A stream endpoint that holds no stream of its own.

```python
class StdioStorage(IOStorageBase):
    scheme: ClassVar[str] = "stdio"
```

The constructor takes no arguments. `capabilities` and `as_text` are
`IOStorageBase`'s, so this too declares `OPEN_READ | OPEN_WRITE` and renders as
`"-"`.

### open(key, mode, \*, size=None)

Selects the process stream by `mode`, so one instance serves either direction
and picks up a `sys.stdin` / `sys.stdout` redirected after construction. Both
are used through their `.buffer` when they have one.

`"rb"` reads `sys.stdin` through a read-only view that hides `seek`, so
`s3transfer` takes its buffered upload path — some streams that are not truly
seekable report otherwise, Windows stdin among them.

`"wb"` writes `sys.stdout` through a write-only view, so a download always
streams sequentially even when stdout is redirected to a seekable file: a
`>>`-opened file lands every write at the end regardless of position, which a
seek-based parallel download would interleave. That view holds nothing from
`open` time — it reads `sys.stdout` again on every write, as the AWS CLI's
writer does — and its `close` flushes `sys.stdout.buffer` without closing it.
The transfer closes the view as the item settles, so a stdout that cannot take
the bytes (a full disk, a reader that left the pipe) fails the item, and a
`mv` keeps its source. The bytes a failed flush refused stay in that buffer,
and Python tries them again when the process exits (exit status 120); what
becomes of them is the application's, whose stdout it is.

Raises: `ValidationError` ([`./exceptions.md`](./exceptions.md)) when `mode` is
`"rb"` and this process has no `sys.stdin`, rather than letting a transfer
worker receive an unusable file object. The error names no operation of its
own: the run that invoked the storage stamps
the one it is performing — the streaming `cp` that reads stdin reports `"cp"`
(`mv` rejects a stream source before opening it) — while a direct call leaves
`operation` as `None`.
Stdout has no such precondition, again like the AWS CLI: a process without one
fails on the writer's first `write`, from inside the transfer, so it is that
item's failure (`'NoneType' object has no attribute 'write'`) and not a reason
for the run not to start. An empty object, which writes nothing, fails the
same way when the writer is closed.

## TextIOStorageBase

The base of a stream endpoint that trades in text. A subclass implements
`open_text`, returning a text stream; `open` presents it to the transfer as
bytes in `encoding`. Derive from it for a text source or destination of your
own; [`TextIOStorage`](#textiostorage) is the one for a text stream you hand
over.

```python
class TextIOStorageBase(IOStorageBase):
    def __init__(self, *, encoding: str = "utf-8") -> None: ...

    @abstractmethod
    def open_text(self, key: str, mode: Literal["r", "w"]) -> TextIO: ...
```

`encoding` is the encoding of the object's bytes; a name `codecs.lookup` does
not know raises `InvalidValueError` from the constructor. `open_text` is
abstract, so a subclass that does not implement it cannot be instantiated.

### open_text(key, mode)

The text stream to read (`"r"`, an upload) or write (`"w"`, a download).
`key` is `open`'s, which carries nothing for a single endpoint. The transfer closes what
`open_text` returns once the item settles: a stream it opens for the transfer
(a file, say) is closed for it, and one that must stay open goes back behind a
view whose `close` only flushes, as `TextIOStorage` returns the caller's.

```python
class Cp932File(TextIOStorageBase):
    def __init__(self, path):
        super().__init__(encoding="utf-8")          # the object's encoding
        self._path = path

    def open_text(self, key, mode):
        return open(self._path, mode, encoding="cp932", newline="")

s3.cp(Cp932File("report.txt"), "s3://bucket/report.txt")
```

### open(key, mode, \*, size=None)

Calls `open_text` with `"r"` for `"rb"` or `"w"` for `"wb"`, and returns its
stream behind an incremental codec: encoding on read for an upload, decoding on
write for a download. `size` is ignored. Each call builds a codec of its own,
and a single encoder or decoder spans the whole transfer, so a stateful codec
behaves as one stream per transfer — utf-16 emits its BOM once, not per chunk
and not once per instance. Closing the codec closes the text stream, after a
download's last characters are written, even when writing them fails.

The stream is read and written in order (the codec offers no `seek`), so an
upload takes the transfer engines' buffered path and a download lands in order
from the stream's current position. Text that will not convert fails the
transfer — on a download, an object that is not valid text in `encoding` or a
character the stream cannot write; on an upload, bytes the stream cannot read
in the encoding it was opened with, or a character `encoding` cannot encode. A failed download
leaves in the stream whatever was decoded before the failure. Either way the
item's `OpResult.error` is a `Boto3S3Error` with the `UnicodeDecodeError` or
`UnicodeEncodeError` on `__cause__`, on either transfer engine.

## TextIOStorage

A text stream the caller hands over, as a stream endpoint.

```python
class TextIOStorage(TextIOStorageBase):
    def __init__(
        self, stream: SupportsRead[str] | SupportsWrite[str], *, encoding: str = "utf-8"
    ) -> None: ...
```

`stream` is the caller's text file-like object: anything with a `read` that
returns `str` for an upload or a `write` that takes `str` for a download,
whatever class it is. A binary stream goes through [`IOStorage`](#iostorage)
instead. One whose class makes it binary — an `io.RawIOBase` or
`io.BufferedIOBase`, such as `io.BytesIO`, a file opened `"rb"` or `"wb"`, or
`sys.stdout.buffer` — raises `ValidationError` from the constructor; no other
stream is checked, a binary `tempfile.NamedTemporaryFile` or
`SpooledTemporaryFile` included, and what the
wrong kind leads to is not specified. `encoding` is
[`TextIOStorageBase`](#textiostoragebase)'s.

The stream carries the object as text: the encoding it was opened with and its
newline translation apply to what is read and written. It is never swapped for
its `.buffer` — text it has read ahead would be skipped and the encoding it was
opened with ignored — so pass the bytes as they are through `IOStorage` or
[`StdioStorage`](#stdiostorage) instead.

**The caller's stream is never closed by this class.** `open_text` returns it
behind a view whose `close` only flushes it.

The class relies on the stream keeping the `io` module's contract and does not
check it: `read` returns `str` and an empty string at the end, and `write`
takes `str`.

### open_text(key, mode)

Returns the caller's stream behind that view, whichever `mode`. `key` is
ignored.

## LocalFileGenerator

The customizable local directory walk — this library's counterpart to the AWS
CLI's file generator, scoped to the local filesystem. It is a public extension
point: an application subclasses it, overrides the public methods it wants, and
injects an instance with `LocalStorage(path, walker=...)`. No surgery on
`LocalStorage` itself is needed or intended.

`list_files` reproduces the AWS CLI's observable behaviour: the same depth-first
traversal whose per-directory sort key appends `os.sep` to directory names and
compares with separators normalized to `/`, so the stream comes out in S3's
UTF-8 byte order (`foo.txt` before `foo/bar`), and the same skip-with-warning
rules for nonexistent, special and unreadable files, broken symlinks and the
invalid-timestamp epoch fallback.

The class is **stateless across a walk**. Every per-walk input — the symlink
policy, the warning channel, the producing storage — rides on the
`LocalScanOptions` passed in, never on the instance, so one walker may be
shared by several `LocalStorage` instances and each scan stamps its own
storage.

```python
class LocalFileGenerator:
    have_dir_fd: ClassVar[bool]
    dir_open_flags: ClassVar[int]
    EPOCH_TIME: ClassVar[datetime]

    def list_files(
        self, root: str, options: LocalScanOptions
    ) -> Iterator[LocalFileInfo]: ...
    def list_file_pages(
        self, root: str, options: LocalScanOptions
    ) -> Iterator[list[LocalFileInfo]]: ...
    def walk_dir(
        self,
        dir_path: str,
        options: LocalScanOptions,
        *,
        strip: int,
        notify: Callable[[str], None],
        detector: LoopDetector | None,
    ) -> Iterator[list[LocalFileInfo]]: ...
    def restat_leaf(
        self,
        path: str,
        info: LocalFileInfo,
        *,
        options: LocalScanOptions,
        notify: Callable[[str], None],
    ) -> LocalFileInfo | None: ...
    def promoted_directory(
        self,
        info: LocalFileInfo,
        st: os.stat_result,
        *,
        is_symlink: bool,
    ) -> LocalFileInfo: ...
    def root_info(
        self,
        root: str,
        *,
        options: LocalScanOptions,
        notify: Callable[[str], None],
    ) -> LocalFileInfo | None: ...
    def scan_children(
        self,
        dir_path: str,
        *,
        strip: int,
        options: LocalScanOptions,
        notify: Callable[[str], None],
    ) -> list[WalkChild]: ...
    def entry_stat_result(
        self, entry: os.DirEntry[str]
    ) -> os.stat_result | None: ...
    def classify_child(
        self,
        entry: os.DirEntry[str],
        full: str,
        dir_fd: int | None,
        *,
        options: LocalScanOptions,
        notify: Callable[[str], None],
    ) -> WalkChild | None: ...
    def dir_child(
        self, entry: os.DirEntry[str], full: str, st: os.stat_result
    ) -> WalkChild: ...
    def symlink_child(
        self,
        entry: os.DirEntry[str],
        full: str,
        *,
        notify: Callable[[str], None],
    ) -> WalkChild | None: ...
    def finalize_children(
        self, children: list[WalkChild]
    ) -> list[WalkChild]: ...
    def normalize_sort(self, children: list[WalkChild]) -> list[WalkChild]: ...
    def should_ignore_file(
        self, path: str, *, follow_symlinks: bool, notify: Callable[[str], None]
    ) -> bool: ...
    def triggers_warning(
        self, path: str, notify: Callable[[str], None]
    ) -> bool: ...
    def should_ignore_entry(
        self,
        entry: os.DirEntry[str],
        full: str,
        dir_fd: int | None,
        st: os.stat_result,
        *,
        options: LocalScanOptions,
        notify: Callable[[str], None],
    ) -> bool: ...
    def stat_info(
        self,
        entry: os.DirEntry[str],
        full: str,
        st: os.stat_result,
        notify: Callable[[str], None],
    ) -> LocalFileInfo: ...
```

`have_dir_fd` is whether this platform can scan a directory through its file
descriptor and stat or open entries relative to it. It is a feature probe
rather than an `os.name` test, so any platform missing the APIs degrades
correctly; it is true on POSIX and false on Windows, whose directory scan
returns entry attributes inline instead. `dir_open_flags` are the flags for the
one `open()` that turns a directory path into that descriptor. `EPOCH_TIME` is
the timestamp stamped on a file whose mtime UTC cannot represent — outside
`datetime`'s range, or on Windows from about half a day before 1970 back or
after about 3001. The AWS CLI
tests the mtime in the host's local zone instead, so an mtime within the
zone's offset of those limits falls back there and keeps its UTC value here.

**The override seams, finest first.** Extend at the smallest layer that fits:
`should_ignore_entry` (one entry's vetting), `entry_stat_result` (the one stat
per entry at scan time), `stat_info`, `dir_child` and `promoted_directory` (one
entry's `LocalFileInfo`), `classify_child` (one directory entry to a
`WalkChild` or a skip), `finalize_children` (a directory's children as a
whole), `scan_children` (how a directory is read), `restat_leaf` (one leaf as
it is at the moment it is emitted), `walk_dir` (how the tree is descended),
`list_file_pages` (the paged entry point), `list_files` (the flat one).

Three invariants an override must preserve. `compare_key` is stamped in
`scan_children`, before `finalize_children` runs, so any injected child needs
its own `compare_key` stamped as `info.key[strip:]`. `FileInfo.storage` is
*not* the walker's to set — `list_file_pages` stamps the producing backend on
each yielded page, before the visibility filter — so an override shapes the
subtree from `compare_key`, `key` and `kind`, not from a backend handle. And a
child injected as a leaf is stat'ed again by `restat_leaf` when its turn comes,
so one that is not a live filesystem path needs that seam overridden too —
otherwise the yield-time stat fails and warn-skips it as missing.

**Under a converting `filename_encoding`.** The walk runs on the form Python's
`os` functions take (`LocalStorage.os_path`): `root`, `dir_path`, `full` and
`path` are that form, and so is every path in a warning a method builds —
`list_file_pages` hands the warnings on as the storage's text. `scan_children`
turns each child's `sort_name` and `info.key` into text before it stamps
`compare_key` and calls `finalize_children`, so from `finalize_children` on —
the sort, the filter, the yielded entries — everything is text, in the text's
order, and `walk_dir` descends a sub-directory by its text name converted back.
A `scan_children` that builds its own children converts them the same way. The
walk reads the encoding from `options.storage`, so options built without a
storage convert nothing.

### list_files(root, options)

Yields every file under `root` recursively as a flat stream in byte order.
`list_file_pages` flattened; see it for the walk semantics.

### list_file_pages(root, options)

Yields the files under `root` recursively as byte-ordered pages — the paged
form that drives `LocalStorage.scan_pages`. One page per directory file run:
the sorted entries between two sub-directory descents. A directory's files can
only surface once its `os.scandir` has been read in full and sorted, and they
are handed off just before the next descent, so a page never spans two
directory reads and a consumer can overlap the next read. The pages concatenate
to `list_files`'s flat stream.

`root` is the absolute directory path **with a trailing `os.sep`**, in the OS
form under a converting `filename_encoding` (see above). Each
`LocalFileInfo.key` is the absolute path with `os.sep` folded to `/`, and
`compare_key` is relative to that directory — the axis `options.filter`
matches.

The fields of `options` this reads: `on_warning` (the warning channel, dropped
when `None`), `enumerate_all_entries`, `follow_symlinks`,
`detect_symlink_loops`, `skip_unreadable`, `filter`, and `storage`. Under
`enumerate_all_entries` the root leads in a one-record page and each descended
directory rides the page flushed before its children. `filter` is applied here,
on the yielded pages, *after* the vetting battery and after the producing
backend is stamped, so a predicate can read `info.stat_result` and
`info.storage`. A `filter` that is a `GlobFilter` also prunes the walk before
the vetting: `scan_children` drops by name a file the rules exclude and a
directory under which they exclude everything (`GlobFilter.excludes_below`),
and `walk_dir` does not descend such a directory, so what the rules exclude is
never looked at and draws no warning — where the AWS CLI vets every entry, and
warns, before filtering. Any other predicate, the same rules inside a function
included, runs only after the vetting. The root itself is vetted with
`should_ignore_file`; its children per entry in `scan_children`.

`detect_symlink_loops` takes effect only together with `follow_symlinks`, since
a cycle requires a followed link; without both, no `LoopDetector` is built and
the walk pays no per-directory stat for it.

### walk_dir(dir_path, options, \*, strip, notify, detector)

The depth-first recursion behind `list_file_pages`, and the seam for changing
how the tree is descended. Each directory's `scan_children` is read and sorted
in full, its files collected into a run, and the run handed off as one page just
before descending into each sub-directory — via `self.walk_dir`, so an override
applies at every level.

Each leaf is re-stat'ed through `restat_leaf` just before its turn, since a name
classified when its parent was scanned may have changed while the earlier
siblings' subtrees were being read: one that is gone is warn-skipped, one that
has become a directory is descended — by the bare name it sorted under, the
separator being appended only to names that were directories at scan time — and
one that is still a leaf carries the size and mtime it has at that moment.

`dir_path` has already been vetted, by `list_file_pages` for the root and by
the parent's `scan_children` for a child. `strip` is the prefix length of the
directory passed to `list_file_pages` and stays constant across the recursion;
`scan_children` uses it to stamp `compare_key`. `notify` is the warning sink.
`detector`, when present, guards symlink cycles: a sub-directory whose identity
matches an ancestor is skipped with a `Symbolic link loop detected` warning.

Override it and return early for a directory to prune its subtree, or
re-implement the loop to cap depth — preserving the depth-first byte order
`sync`'s merge-join relies on. `compare_key` stamping and `options.filter` are
not this method's job, with one exception: when `options.filter` is a
`GlobFilter` that excludes everything below a sub-directory
(`excludes_below` on its `compare_key` and `key`), the loop does not descend
it — whichever `scan_children` produced it, and for a leaf that became a
directory at its turn.

### restat_leaf(path, info, \*, options, notify)

One already-classified leaf as it is at the moment `walk_dir` emits it, or
`None` to drop it — the walk's second and last stat of a leaf, and the one the
AWS CLI takes per name in its own descent loop. Returns the record to yield.

A single `os.stat` on `path` decides three outcomes. It fails: the
`triggers_warning` battery runs on the path — normally "File does not exist.",
a warning and exit code 2 — and the leaf is dropped; a battery that finds
nothing (the race healed since the stat) warns with the failed stat's own
error instead, so the leaf is never dropped silently. A stale record is never
submitted for a transfer that would then fail to open it (the complete view first tries the link's own lstat: a
leaf that became a dangling link or a loop is kept as that lstat leaf, warned
only when links are followed — `classify_child`'s failed-follow rule, applied
at the leaf's turn). It reports a directory: the returned record is the
promoted directory (`promoted_directory`), which `walk_dir` descends, so the
children of a name swapped for a directory are transferred rather than the name
being submitted as a file. Otherwise: `info` itself with `size`, `mtime` and
`stat_result` refreshed from this stat, which is where the AWS CLI takes every
leaf's size and timestamp, so what is transferred and what `sync` compares is
the file as of its turn. An mtime this stat cannot represent stamps
`EPOCH_TIME` as `stat_info` does and sends the file's one invalid-timestamp
warning from here, where the AWS CLI takes the timestamp, so a timestamp that
became representable since the scan draws none — `stat_info` stamps the
scan-time record silently.

`is_symlink` is left as classified — re-testing it would cost a second syscall
per leaf. A record whose classification stat is a symlink's own (the complete
no-follow view, or an lstat-style `entry_stat_result` override) is returned
untouched, so a walker that keeps a link as its own leaf is not contradicted by
a followed re-stat. A name that has become a symlink to a directory while
symlinks are not followed emits nothing in the normal view — the AWS CLI
descends it and its own recursion then drops it silently — while the complete
view keeps the leaf record it already has.

Override it to `return info` in a walker whose `scan_children` yields entries
that are not live filesystem paths, which saves the syscall and is what keeps
synthetic children in the stream. The reverse race — a directory that stopped
being one — belongs to `scan_children` instead.

### root_info(root, \*, options, notify)

Returns the scanned path's own entry for the complete-enumeration view, or
`None` when it cannot be classified. `root` is the absolutized path being
scanned, with a trailing separator. Its `compare_key` is the empty string,
because the record represents the scanned path itself; that value sorts before
every child key, so the record leads the stream. Note that a glob filter sees
that `""` — a lone `*` matches it, a non-empty literal does not.

A directory key carries the trailing separator and is descended; any other
scanned path is the scan's sole leaf. `stat_result` is the followed stat, or
the lstat selected when symlinks are not followed or a follow failed, and
`is_symlink` reflects the scanned path itself.

### scan_children(dir_path, \*, strip, options, notify)

Returns one directory's vetted children as final `WalkChild` entries — the
enumeration layer, and the seam for changing *how* a directory is read.

It scans `dir_path` once with `os.scandir`, turns each entry into a `WalkChild`
through `classify_child` (a skip returns `None`), stamps each surviving child's
`compare_key` as `info.key[strip:]`, and hands the list to `finalize_children`,
which sorts it. Where the platform allows, the directory is opened once and
scanned through its own descriptor, so each entry's stat and readability probe
are directory-relative.

A path contributes at most one child, never two: a followed symlink describes
its target, and a non-followed symlink in the complete view describes the link
itself.

When `options.filter` is a `GlobFilter`, an entry the rules exclude by its name
never reaches `classify_child`: a file they exclude, or a directory under which
they exclude everything (`GlobFilter.excludes_below`). The decision uses the
key and `compare_key` the default `stat_info` and `dir_child` stamp, from the
name and the type the scan reports, so the entry is not stat'ed, vetted or
warned about. A symlink is classified first, since only its stat says what it
leads to.

A directory that cannot be opened or scanned — replaced, removed or locked away
in the race between its parent's scan and this descent — is put through the
`triggers_warning` battery and yields an empty list, so the walk goes on. With
symlinks not followed, that re-test first strips the trailing separator a
descended directory is addressed with and tests the
name itself, as the AWS CLI's `should_ignore_file` does at the top of each
descent: a directory that became a symlink is skipped silently rather than
followed. If that battery finds
nothing wrong, the `OSError` propagates instead of pruning silently. That
handling is scoped to establishing the scan; a per-entry `OSError` raised
mid-scan propagates. The directory-relative vetting cannot see the full-path
limits — a symlink cycle stopped by the kernel, an over-long path — so a child
past one is admitted here; the full-path open of its own descent, or a leaf's
re-stat at its turn (`restat_leaf`), then fails and warn-skips it, as the AWS
CLI's full-path stat would, rather than letting it fail at transfer time. A
one-level scan, which has no descent and no re-stat, yields such a child as it
is.

An override should reuse `classify_child`, `dir_child` and `normalize_sort`
rather than reproducing the sort key and directory-info shape, and must stamp
`compare_key` on any child it injects.

### entry_stat_result(entry)

The **scan's** stat accessor — one snapshot per entry, and a single-point
override seam. `classify_child` calls it once and threads the result through
everything downstream — the vetting, the file-versus-directory decision, the
size and mtime, the loop key, and the stored `stat_result`. The default reads
the directory entry's cache, one syscall for the whole entry, and returns the
**followed** stat, so the walk follows symlinks like `aws s3`. It is not the
yield-time accessor: a leaf is stat'ed once more when its turn comes
(`restat_leaf`, which leaves a record classified from a link's own stat alone
and so keeps an lstat-based walk's rule). Override that one too for a walk whose
every stat must come from one place.

Override it to return the link's own lstat and the walk turns lstat-based in
one place, still one syscall: a symlink then surfaces as its own entry, a
symlinked directory is not descended because its mode is not a directory, and
size, mtime and `stat_result` all describe the link. The readability probe in
`should_ignore_entry` still opens through the link, so pair the two overrides
to also admit broken links.

`None` — an `OSError` — makes the caller treat the entry as gone.

### classify_child(entry, full, dir\_fd, \*, options, notify)

Turns one directory entry into a `WalkChild`, or returns `None` to skip it —
the natural per-entry override point, and the owner of the single stat.

Symlinks are decided first, on a free type test: with symlinks not followed,
the complete view returns the link's own lstat leaf and the normal view skips
it — silently when `os.path.islink` on the full path agrees. When it does not
(the directory grants no search permission, or the entry raced away), the
entry is vetted by full path as aws-cli vets it, which normally warns "File
does not exist." and skips; an entry the vetting passes goes on to be
classified below. Then `entry_stat_result` is taken once. A `None` stat warns; the
complete view falls back to the link's lstat and the normal view skips. A stat
that itself reports a symlink — which only an lstat-style override produces —
is its own vetting-free leaf. Otherwise the normal view vets the entry through
`should_ignore_entry`, and the kind is keyed on that same stat: a directory
becomes `dir_child`, anything else `stat_info`. Keying on the stat rather than
a fresh directory probe is what lets an lstat override classify a symlinked
directory as a non-descended entry.

`full` is the entry's absolute path; `dir_fd` is the owning directory's
descriptor, or `None` where the platform has none.

### dir_child(entry, full, st)

Builds a sub-directory's `WalkChild`: a `DIRECTORY`-kind `LocalFileInfo`
carrying `st` and the entry's symlink flag, a `sort_name` ending in a trailing
`os.sep` so the directory sorts after a sibling file of the same stem, an info
key ending in `/` (the appended separator is folded with the rest of the path),
and a `loop_key` of `(st_dev, st_ino)` — `None` when the inode number is zero,
which some FAT, exFAT and FUSE volumes report, so loop detection fails open
there.

### promoted_directory(info, st, \*, is_symlink)

Builds the `DIRECTORY`-kind record for a leaf that `restat_leaf` found to be a
directory at its turn — the yield-time counterpart of `dir_child`, from the same
re-stat. `st` is the followed stat, and the key and `compare_key` are the leaf's
plus the separator the sort appends to a directory, so the subtree lands where
the leaf sorted rather than where a directory of that name would have. `info` is
the leaf record the scan built, and `is_symlink` says whether the name is a link
now — the walk knows only that it was not one at scan time.

### symlink_child(entry, full, \*, notify)

Builds a symlink's own leaf for the complete no-follow or follow-failure view.
It is lstat-based, so size, mtime and `stat_result` describe the link rather
than its target, and vetting-free, since a link is a name plus a target with no
content to probe — a broken link is a returned entry like any other. The child
is never descended (`loop_key` is `None`). Returns `None` when the entry raced
away and even the lstat failed.

### finalize_children(children)

Produces a directory's final child list from its vetted, `compare_key`-stamped
children — the seam for shaping a directory as a whole before the walk consumes
it. The default is exactly `normalize_sort`.

The list arrives **unsorted**, so pruning here happens before the sort; call
`super().finalize_children` or `normalize_sort` for byte order. **Dropping a
`DIRECTORY` child prunes its whole subtree**, because the walk never descends
what this does not return. A `GlobFilter` in `options.filter` already prunes by
itself (`list_file_pages`), so this is the seam for a walker that excludes by
rules of its own; such a backup walker normally customizes only this method.

Note that a `finalize_children` override prunes by its own rules and never sees
`options.filter`, so it does not by itself justify setting
`scan_pages_filters`.

### normalize_sort(children)

Sorts children into the AWS CLI's byte order, in place, and returns the list.
The sort folds `os.sep` to `/`, so string order equals UTF-8 byte order — S3's
exact key order — and a directory `foo/` sorts after a sibling file `foo.txt`,
since `/` is `0x2F` and `.` is `0x2E`.

### should_ignore_file(path, \*, follow_symlinks, notify)

The path-based vetting used for the walk root, which has no directory entry to
read: a silent skip for a symlink when symlinks are not followed (with a
trailing separator stripped first so the link itself is tested), then the
`triggers_warning` battery. Returns whether the path is to be skipped. The
per-entry hot path uses `should_ignore_entry` instead. A `sync` or a recursive
`cp` / `mv` asks it about the source root before the run as well, and refuses
a root it would skip rather than walking an empty source
([`operations/sync.md`](./operations/sync.md)).

### triggers_warning(path, notify)

The warn-and-skip battery on a path, the AWS CLI's: the path does not exist,
then it is a character or block special device, FIFO or socket, then it is not
readable. Returns whether any check fired, having sent
that check's message to `notify`. Used for the root, for a directory whose scan
could not be established, for a leaf whose re-stat fails at its turn
(`restat_leaf`), and for the near-boundary re-vetting.

### should_ignore_entry(entry, full, dir\_fd, st, \*, options, notify)

The same battery on one entry's already-taken stat, the directory-entry form of
`triggers_warning`. It decides only whether a *present* entry is ignorable — a
special file, or one the process cannot read — since the no-follow skip and the
"does not exist" case belong to `classify_child`. The readability probe is
directory-relative where the platform allows. Under
`options.skip_unreadable=False` a file is not probed, so an unreadable one is
kept; a directory is probed either way.

One refinement on the probe's failure path: an entry whose full-path resolution
fails, because it exceeds the host's path limit or raced away, warns "File does
not exist." rather than "not readable", matching the AWS CLI, which vets by
full path and probes existence first. A genuinely unreadable present entry
still warns "not readable".

### stat_info(entry, full, st, notify)

Builds one file entry's `LocalFileInfo` from the stat `classify_child` already
took, at scan time. It never fails: the race case was handled upstream, and an
mtime UTC cannot represent, as above, keeps the file and stamps
`EPOCH_TIME`. The warning for it is sent from
here only for a link's own stat, which no re-stat follows; a regular file's
record is stamped silently and warns at its turn (`restat_leaf`), or from the
scan when a one-level scan keeps this record. The info carries `st` as
`stat_result` and the entry's symlink flag.

Of what this stamps, `size`, `mtime` and `stat_result` are refreshed by
`restat_leaf` when the leaf's turn comes, which is where the AWS CLI takes them;
everything else survives to the stream. So an override that *rewrites* those
three rather than adding to the record pairs with that seam, while a link leaf
and a non-recursive scan keep the record built here as it is.

## WalkChild

One vetted child of a directory — the element `scan_children` yields to the
walk, and part of the walk override contract.

```python
class WalkChild(NamedTuple):
    sort_name: str
    info: LocalFileInfo
    loop_key: tuple[int, int] | None
```

`sort_name` is the name the byte-order sort keys on: a plain file name, or a
directory name with a trailing `os.sep` appended so that a directory sorts
after a sibling file of the same stem. `walk_dir` also joins it onto the parent
path to reach a sub-directory, so the separator it carries is load-bearing, not
decorative.

`info` is the entry's `LocalFileInfo` ([`./results.md`](./results.md)): a
`FILE`-kind entry for a file, or a `DIRECTORY`-kind one for a sub-directory,
which the walk recurses into rather than yields — unless
`enumerate_all_entries` is set, in which case the directory's own record is
emitted on the page flushed just before its descent.

`loop_key` is a directory's `(st_dev, st_ino)` identity for cycle detection. It
is `None` for a file, and also `None` when the identity is unknown, which makes
loop detection fail open for that subtree.

Being a `NamedTuple`, it unpacks positionally — `for sort_name, info, loop_key
in ...` is how the walk consumes it — and its fields are equally reachable by
name. A subclass re-implementing `scan_children` builds these through
`classify_child` or `dir_child` and orders them with `normalize_sort`, so it
need not reproduce the sort key or the directory-info shape.

## LoopDetector

An ancestor-stack guard against symbolic-link cycles in a recursive walk. It is
a reusable building block: `LocalFileGenerator`'s walk drives it under
`detect_symlink_loops`, and an application walking its own backend can use it
directly.

```python
class LoopDetector:
    def __init__(self, root: str) -> None: ...
    def is_cycle(self, path: str) -> bool: ...
    def is_cycle_key(self, key: tuple[int, int] | None) -> bool: ...
    def leave(self) -> None: ...
```

It tracks the `(st_dev, st_ino)` identity of every directory on the path from
the root down to the one being descended — an **ancestor stack**, not a global
visited set. A directory whose identity matches an ancestor is a cycle; a
legitimate diamond, two symlinks to the same external directory, is still
followed on both arms.

It **fails open**: a directory with no stable identity — an `os.stat` error, or
the zero inode number some FAT, exFAT and FUSE volumes report — never matches
an ancestor, so the walk keeps descending rather than risk a false positive.

The constructor seeds the stack with `root`'s identity.

The usage contract is that a non-cycle answer **pushes**, so it must be paired
with a `leave` once the descent returns:

```python
if detector.is_cycle(subdir):
    ...          # skip: descending would loop
else:
    try:
        ...      # recurse into subdir
    finally:
        detector.leave()
```

### is_cycle(path)

Whether descending `path` would re-enter an ancestor. Stats `path` for its
identity. On `False` the identity is pushed as the stack's new tip.

### is_cycle_key(key)

`is_cycle` for a caller that already holds the `(st_dev, st_ino)` pair, so a
walk that captured the identity from an entry's cached stat never restats just
to check. `None` fails open: it is pushed, and never matches an ancestor.

### leave()

Pops the directory pushed by the matching non-cycle `is_cycle` or
`is_cycle_key` call.
