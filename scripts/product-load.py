"""Run inside the temporary Kubernetes Job started by the web panel or PowerShell."""

import json
import re
import sys
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from http.client import HTTPConnection, HTTPException


# 脚本同时作为独立文本注入压测 Job；输出约定由平台从日志读取。
# 限制副本名为本商城生成的 DNS 标识，异常响应头归入未识别计数。
# 保留人可读的统计行，现有命令行流程仍可以跟踪结果。
REPORT_PREFIX = "KUBELAB_LOAD_REPORT "
POD_NAME = re.compile(r"[a-z0-9](?:[-a-z0-9]*[a-z0-9])?")


# 每个线程发送请求直到同一单调时钟截止时间。
# 每次请求单独建立 TCP 连接，便于观察 ClusterIP 对连接的分发。
# 每个线程单独累计计数，结束时再统一汇总。
def send_requests(deadline: float, path: str) -> tuple[int, int, Counter[str]]:
    # 各线程用实际剩余时间作为 HTTP 超时上界。
    # 客户端重用参数，每次连接都从服务端点重新出发。
    # 线程执行结束后返回该线程的成功与失败计数。
    succeeded = failed = 0
    by_pod: Counter[str] = Counter()
    while (remaining := deadline - time.monotonic()) > 0:
        connection = HTTPConnection("store-product", 8000, timeout=min(3, remaining))
        try:
            connection.request("GET", path, headers={"Connection": "close"})
            response = connection.getresponse()
            response.read()
            # 将收到的 HTTP 200 与其余响应分别计数。
            # 网络异常和超时也属于失败请求。
            # finally 负责关闭 HTTP 连接以释放描述符。
            if response.status == 200:
                succeeded += 1
                # 旧镜像没有响应头时仍会增加 HTTP 200 总数。
                # 归属统计只收录格式可识别的 Pod 名称。
                pod = response.getheader("X-Kubelab-Pod") or ""
                if len(pod) <= 253 and POD_NAME.fullmatch(pod):
                    by_pod[pod] += 1
            else:
                failed += 1
                time.sleep(0.1)
        # 失败后稍作等待，让同一个后端错误不会引起客户端忙循环。
        # 下一轮请求仍使用新的连接以观察 Service 路由。
        except (HTTPException, OSError):
            failed += 1
            time.sleep(0.1)
        finally:
            connection.close()
    return succeeded, failed, by_pod


# 此脚本由 PowerShell 命令和网页 Job 共用。
# HTTP 查询标记把本轮测试与日常服务访问分开。
# 统计速率以实际经过时间为准，适应连接超时带来的收尾延迟。
def main() -> int:
    workers, duration = map(int, sys.argv[1:3])
    path = f"/api/products/p1?load_test={sys.argv[3]}"
    print(f"Target: http://store-product:8000{path}", flush=True)
    print(f"Workers: {workers}, duration: {duration}s", flush=True)
    # 线程池在所有未来结果都收到后退出。
    # 同一轮压测使用统一截止时间，减少启动略有错位的影响。
    # 继续输出兼容现有 PowerShell 和演示说明的汇总行。
    start = time.monotonic()
    with ThreadPoolExecutor(max_workers=workers) as pool:
        requests = [pool.submit(send_requests, start + duration, path) for _ in range(workers)]
        totals = [request.result() for request in requests]
    succeeded = sum(result[0] for result in totals)
    failed = sum(result[1] for result in totals)
    # 汇总在所有线程退出之后执行，分布与成功总数来自同一轮采样。
    # 未归属的成功请求在报告中保留，便于识别旧镜像或缺失的响应头。
    by_pod: Counter[str] = Counter()
    for _, _, counts in totals:
        by_pod.update(counts)
    report = {
        "version": 1,
        "succeeded": succeeded,
        "failed": failed,
        "unattributed": succeeded - sum(by_pod.values()),
        "pods": dict(by_pod),
    }
    rate = succeeded / (time.monotonic() - start)
    print(f"HTTP 200: {succeeded}, failed: {failed}, HTTP 200/s: {rate:.1f}", flush=True)
    # 报告只写一行，平台可以通过少量尾部日志读取。
    # 零成功时也输出已有计数，再用非零状态向 Job 标记失败。
    print(REPORT_PREFIX + json.dumps(report, separators=(",", ":")), flush=True)
    return 0 if succeeded else 1


if __name__ == "__main__":
    sys.exit(main())
