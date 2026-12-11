# Add `greet` to hello.py

Add a function to `hello.py`:

```python
def greet(name: str, *, shout: bool = False) -> str
```

## Behaviour
- `greet("Ada")` returns `"Hello, Ada!"`.
- Leading and trailing whitespace in `name` is stripped: `greet("  Ada ")` returns `"Hello, Ada!"`.
- An empty or whitespace-only name raises `ValueError`.
- With `shout=True` the whole greeting is upper case: `greet("Ada", shout=True)` returns `"HELLO, ADA!"`.

## Interface (the acceptance tests use exactly this)
- `from hello import greet`, with the signature above.

## Out of scope
Everything else in the repo stays as it is; its existing tests must keep passing.
