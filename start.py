import os

MODE = os.getenv("MODE", "").strip().lower()

if MODE in {"hello", "test", "ping"}:
    import hello
    hello.main()
else:
    import runpy
    runpy.run_module("main", run_name="__main__")
