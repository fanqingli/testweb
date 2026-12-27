"""真实考试第二套题：每次网络请求（含失败的）先落盘计数，累计到 104 次就拒发；不重试。
main：3 位专家用固定模型；其余：只有沈书仪，换成参数里的 member，只用于比较，不改仓库里的分配。"""
import json, shutil, sys, threading
from pathlib import Path
from mirosim import cli
from mirosim.core import openai_backend as ob
CAP, HOME = 104, Path.home() / "mirosim-trial/exam-live-2"
DOMAIN = Path.home() / "repos/testweb/mirosim/experts/advertising"
log, lock, send = HOME / "requests.log", threading.Lock(), ob._http_post
HOME.mkdir(exist_ok=True)
def counted(url, headers, body, timeout):
    with lock:
        n = len(log.read_text().splitlines()) if log.exists() else 0
        if n >= CAP:
            raise RuntimeError(f"已发满 {CAP} 次请求")
        with log.open("a") as f: f.write(f"{json.loads(body)['model']} {url}\n")
    return send(url, headers, body, 240)
make = cli.from_tier
def from_tier(*a, **k):
    b = make(*a, **k); b._transport = counted; return b
cli.from_tier = from_tier
name, *extra = sys.argv[1:]
domain, calls = DOMAIN, 53
if name != "main":
    domain, calls = HOME / "domains" / name, 17
    if not domain.exists():
        shutil.copytree(DOMAIN, domain)
        for p in (domain / "personas").glob("p_*"):
            if "adcompliance" not in p.name: p.unlink()
        (domain / "personas/model_assignment.json").write_text(json.dumps({"version": 1, "assignments": {"p_adcompliance": name}}))
sys.exit(cli.main(["expert-exam", "--domain", str(domain), "--out", str(HOME / name), "--backend", "openai",
                   "--max-calls", str(calls), "--concurrency", "3", *extra]))
