"""真实试跑：关闭网络重试，调用次数不会超过 --max-calls。"""
import functools, sys
from mirosim import cli
from mirosim.project import runner
runner.from_tier = functools.partial(runner.from_tier, max_retries=0)
sys.exit(cli.main(sys.argv[1:]))
