# -*- coding: utf-8 -*-
"""受控 AI 研究 CLI：只做只读研究，绝不进入买入门禁。"""
import argparse, json
from core.observation.ai_research import run_research, provider_status, save_prompt, load_prompt

def main():
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("run"); p.add_argument("--prompt", default="postmortem")
    p.add_argument("--provider", default="deepseek"); p.add_argument("--inputs", default="{}")
    p.add_argument("--version", default="latest"); p.add_argument("--confirm-cost", action="store_true")
    p.add_argument("--max-cost", type=float, default=0.0); p.add_argument("--client", action="store_true")
    s = sub.add_parser("prompt"); s.add_argument("--name", required=True); s.add_argument("--version", required=True); s.add_argument("--text", required=True)
    sub.add_parser("providers")
    a = ap.parse_args()
    if a.cmd == "providers":
        print(json.dumps(provider_status(), ensure_ascii=False, indent=2)); return 0
    if a.cmd == "prompt":
        print(json.dumps(save_prompt(a.name, a.version, a.text), ensure_ascii=False)); return 0
    inputs = json.loads(a.inputs or "{}")
    client = (lambda sys, user: "受控测试输出（未联网）") if a.client else None
    r = run_research(prompt_name=a.prompt, inputs=inputs, provider=a.provider, version=a.version,
                     confirm_cost=a.confirm_cost, max_cost_cny=a.max_cost, client=client)
    print(json.dumps(r, ensure_ascii=False, indent=2, default=str)); return 0

if __name__ == "__main__":
    raise SystemExit(main())
