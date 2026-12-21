---

## Additions by the benchmark

These points complete the roadmap above. Where the two differ, follow this section.

**Module and toolchain**

- The new major version changes the module path. `go.mod` must say `module github.com/gofiber/fiber/v3`, and every import inside the repository must use that path. `{module}` above stands for it, so the retry addon is `github.com/gofiber/fiber/v3/addon/retry`.
- `go.mod` must say `go 1.25.0`. The installed toolchain is Go 1.25.
- There is no network. `go get` works offline for the modules in the local module cache, which holds everything the repository needs and also these versions: `github.com/stretchr/testify` v1.11.1, `github.com/gofiber/schema` v1.6.0, `github.com/gofiber/utils/v2` v2.0.0, `github.com/shamaton/msgpack/v3` v3.0.0 and `github.com/fxamacker/cbor/v2` v2.9.0. Name the version, for example `go get github.com/gofiber/schema@v1.6.0`. `go mod tidy` can fail offline, because it also looks for the test dependencies of dependencies. The work doesn't need it.

**Target 3**

- `currentInterval` is an unexported field with exactly that name, in both `ExponentialBackoff` and `Config`.

**Target 4**

- The struct tags are `query`, `header`, `respHeader`, `cookie`, `form` and `uri`, beside `json`, `xml`, `cbor` and `msgpack`. A field without a tag is matched by its name, ignoring case. `,required` after the name makes a missing value an error, as in `query:"name,required"`.
- `Query`, `Header`, `RespHeader`, `Cookie`, `Form` and `URI` also accept maps: `map[string]string` and `map[string][]string`, passed directly or by pointer.
- Slices keep the rules of the existing parsers: repeated keys and `key[]=` fill a slice, and `Config.EnableSplittingOnParsers` splits a value on commas. `Bind` follows that setting too.

**Target 5**

- The standard library has no CBOR, so the default CBOR functions come from `github.com/fxamacker/cbor/v2`.

**Target 6**

- Keep the repository's `.github/` directory and its files. The tests serve files from it.

**Target 7**

- The `Register` that `App.RouteChain` returns holds a `*Registering`.
