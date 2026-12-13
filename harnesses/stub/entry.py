"""Stub harness: one model call through the MAEF model proxy, the reply written to output.md.

Exit codes: 0 done, 1 the model call failed, 2 unusable input (no run.json or environment). Stdlib only.
"""

import json
import os
import sys
import urllib.request


def main() -> int:
    try:
        with open(os.environ.get("MAEF_RUN_JSON", "/maef/run.json"), encoding="utf-8") as f:
            run = json.load(f)
        url, key = os.environ["OPENAI_BASE_URL"].rstrip("/") + "/chat/completions", os.environ["OPENAI_API_KEY"]
        system, instruction = run["system_prompt"], run["instruction"]
        out_dir, limit = run["output_dir"], run["harness_options"].get("max_chars")
    except (OSError, KeyError, ValueError):
        return 2
    messages = [{"role": "system", "content": system}, {"role": "user", "content": instruction}]
    body = json.dumps({"model": "maef", "messages": messages}).encode()
    # S310: the URL is the model proxy's, over plain http inside the sandbox network
    request = urllib.request.Request(url, body, method="POST")  # noqa: S310
    request.add_header("Content-Type", "application/json")
    request.add_header("Authorization", f"Bearer {key}")
    try:
        with urllib.request.urlopen(request, timeout=300) as response:  # noqa: S310
            reply = json.load(response)["choices"][0]["message"]["content"] or ""
    except (OSError, KeyError, ValueError):
        return 1
    os.makedirs(out_dir, exist_ok=True)
    with open(os.path.join(out_dir, "output.md"), "w", encoding="utf-8") as f:
        f.write(reply[:limit] if limit else reply)
    return 0


if __name__ == "__main__":
    sys.exit(main())
