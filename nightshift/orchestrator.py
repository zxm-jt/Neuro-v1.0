"""nightshift orchestrator: run the full pipeline step by step."""
import os
import sys
import time
import importlib
import traceback


DEFAULT_OUT_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "tasks", "output")

PIPELINE = [
    "s10_script",
    "s20_tts",
    "s25_cards",
    "s30_render",
    "s50_compose",
    "s60_mark",
]


def _load_step(name):
    module = importlib.import_module("steps.%s" % name)
    if not hasattr(module, "run"):
        raise RuntimeError("step %s has no run(ctx)" % name)
    return module


def _log(msg):
    print("[nightshift %s] %s" % (time.strftime("%H:%M:%S"), msg), flush=True)


def build_ctx(**overrides):
    ctx = {
        "out_dir": DEFAULT_OUT_DIR,
        "publish_mode": "daily",
        "warnings": [],
    }
    ctx.update(overrides)
    os.makedirs(ctx["out_dir"], exist_ok=True)
    return ctx


def run_pipeline(ctx=None, steps=None):
    ctx = ctx or build_ctx()
    order = steps or PIPELINE

    for name in order:
        _log("start %s" % name)
        t0 = time.time()
        try:
            module = _load_step(name)
            ctx = module.run(ctx) or ctx
        except Exception as exc:
            _log("FAIL %s: %s" % (name, exc))
            traceback.print_exc()
            ctx.setdefault("failed", name)
            return ctx
        _log("done %s in %.1fs" % (name, time.time() - t0))

    _log("pipeline complete")
    return ctx


def main(argv=None):
    argv = argv or sys.argv[1:]
    mode = "daily"
    for arg in argv:
        if arg.startswith("--mode="):
            mode = arg.split("=", 1)[1]
    ctx = build_ctx(publish_mode=mode)
    ctx = run_pipeline(ctx)
    if ctx.get("failed"):
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())