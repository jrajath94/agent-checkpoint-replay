"""Run the agent with write-ahead logging, checkpoints, and crash resume.

Fresh run:   run(log_path)
Resume:      run(log_path, resume=True)  -- fsck, drop torn tail, restore the
             latest checkpoint snapshot, continue from the next seq. A tool
             whose result is already logged is never re-executed. Recovery
             applies recorded results after the checkpoint.
"""
import argparse
import json
import os
import time

from . import agent
from . import log as logmod
from . import tools

DEFAULT_CHECKPOINT_EVERY = 5
SLOW_DELAY = 0.3  # seconds per step in --slow mode, so a demo can kill mid-run


def _default_fixtures_dir():
    return os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "fixtures"))


def call_tool(tool, args, store):
    """Dispatch one tool call. store is the runner-owned kv dict."""
    if tool == "kv":
        return tools.kv(store, **args)
    if tool == "calc":
        return tools.calc(**args)
    if tool == "search":
        return tools.search(**args)
    raise ValueError("unknown tool: %r" % (tool,))


def store_from_log(path):
    """Rebuild the kv store from completed (step, result) pairs in the log.

    Only pairs with a logged result count: a step with no result never
    completed, so its intent must not leak into recovered state.
    """
    return _store_from_records(logmod.iter_records(path))


def _store_from_records(records):
    store = {}
    for step, _result in logmod.iter_pairs(records):
        if step["tool"] != "kv":
            continue
        args = step["args"]
        if args["op"] == "put":
            store[args["key"]] = args["value"]
        elif args["op"] == "delete":
            store.pop(args["key"], None)
    return store


def run(log_path, resume=False, checkpoint_every=DEFAULT_CHECKPOINT_EVERY,
        slow=False, fixtures_dir=None):
    fixtures_dir = os.path.abspath(fixtures_dir or _default_fixtures_dir())
    records = []
    truncate_at = None
    needs_delimiter = False
    if resume and os.path.exists(log_path):
        records, truncate_at, needs_delimiter = logmod.recovery_prefix(log_path)

    if records:
        print("RESUME from seq %d (%d records)"
              % (records[-1]["seq"], len(records)), flush=True)
        ckpts = [r for r in records if r["type"] == "checkpoint"]
        state = ckpts[-1]["snapshot"] if ckpts else agent.initial_state()
        if (type(state.get("pc")) is not int or not 0 <= state["pc"] <= agent.NSTEPS
                or not isinstance(state.get("scratch"), dict)
                or not isinstance(state.get("rng_state"), list)):
            raise RuntimeError("cannot resume, invalid agent checkpoint state")
        # The log tail may hold completed results beyond the latest
        # checkpoint. Apply them forward with RECORDED outputs (never call
        # tools) so state matches the log; otherwise we would re-execute
        # an already-logged tool call.
        ckpt_seq = ckpts[-1]["seq"] if ckpts else -1
        for step, result in logmod.iter_pairs(
                r for r in records if r["seq"] > ckpt_seq):
            state = agent.apply(state, step["tool"], step["args"],
                                result["output"])
        store = _store_from_records(records)
        if records[-1]["type"] == "done":
            print("log already complete, nothing to do", flush=True)
            return {"state": state, "kv": store,
                    "actions": [], "steps": 0}
        seq = records[-1]["seq"] + 1
        step_count = sum(1 for r in records if r["type"] == "step")
    else:
        state = agent.initial_state()
        seq = 0
        step_count = 0
        store = {}
    state["scratch"]["fixtures_dir"] = fixtures_dir
    tool, args = agent.next_action(state)
    logmod.repair_tail(log_path, truncate_at, needs_delimiter)
    elog = logmod.EventLog(log_path)
    actions = []

    while True:
        if tool == "DONE":
            break
        elog.append({"type": "step", "seq": seq, "tool": tool,
                     "args": args, "rng_state": state["rng_state"]})
        seq += 1
        output = call_tool(tool, args, store)
        elog.append({"type": "result", "seq": seq, "tool": tool, "output": output})
        seq += 1
        state = agent.apply(state, tool, args, output)
        actions.append((tool, args))
        step_count += 1
        print("STEP %d %s %s" % (step_count, tool, json.dumps(args, sort_keys=True)),
              flush=True)
        tool, args = agent.next_action(state)
        if step_count % checkpoint_every == 0 and tool != "DONE":
            elog.append({"type": "checkpoint", "seq": seq, "snapshot": state})
            print("CHECKPOINT seq=%d" % seq, flush=True)
            seq += 1
        if slow:
            time.sleep(SLOW_DELAY)

    elog.append({"type": "checkpoint", "seq": seq, "snapshot": state})
    seq += 1
    elog.append({"type": "done", "seq": seq})
    elog.close()
    print("DONE steps=%d answer=%r" % (step_count, store.get("answer")), flush=True)
    return {"state": state, "kv": dict(store), "actions": actions,
            "steps": step_count}


def main(argv=None):
    ap = argparse.ArgumentParser(description="checkpoint/replay demo runner")
    ap.add_argument("log", help="path to the JSONL event log")
    ap.add_argument("--resume", action="store_true",
                    help="resume from the latest checkpoint in the log")
    ap.add_argument("--checkpoint-every", type=int, default=DEFAULT_CHECKPOINT_EVERY)
    ap.add_argument("--slow", action="store_true",
                    help="sleep 0.3s per step so a crash demo can kill mid-run")
    args = ap.parse_args(argv)
    run(args.log, resume=args.resume,
        checkpoint_every=args.checkpoint_every, slow=args.slow)


if __name__ == "__main__":
    main()
