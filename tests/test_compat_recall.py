"""SDK 不安装 API 依赖时，也能独立执行 System2。"""
import subprocess
import sys


def test_system2_without_fastapi(tmp_path):
    subprocess.run([sys.executable, "-c", """
import asyncio
import sys
sys.modules["fastapi"] = None
from memhub.config import Settings
from memhub.registry import ComponentFactory
from memhub.system2.system2_agent import System2Agent
from memhub.types import Layer, MemoryNode

settings = Settings(mode="system1", storage_dir=sys.argv[1], system2_catalog_enabled=False,
                    system2_cross_domain_enabled=False)
factory = ComponentFactory(settings=settings)
try:
    factory.vector.upsert([MemoryNode(content="合成资料", layer=Layer.L1_FACT, app_id="app",
                                      user_id="u", embedding=[1.0, 0.0])])
    result = asyncio.run(System2Agent(factory=factory).run(app_id="app", user_id="u"))
    assert result["candidate_facts"] == 1
finally:
    factory.close()
""", str(tmp_path)], check=True)
