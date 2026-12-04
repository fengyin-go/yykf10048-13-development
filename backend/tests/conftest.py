# 测试使用独立的临时数据库，避免污染运行数据；必须在导入 app 之前设置。
import os
import tempfile

os.environ["WORKBENCH_DB"] = os.path.join(
    tempfile.mkdtemp(prefix="workbench-test-"), "test.sqlite3"
)
