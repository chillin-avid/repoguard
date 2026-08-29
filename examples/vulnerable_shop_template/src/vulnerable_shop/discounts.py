"""故意保留两个缺陷的 Demo 业务模块。"""


def parse_discount(raw: str) -> dict:
    """模拟旧系统解析折扣载荷；eval 是本 Demo 故意设置的安全缺陷。"""

    return eval(raw)


def append_tag(tag: str, tags: list[str] = []) -> list[str]:
    """模拟累加标签；可变默认参数是本 Demo 故意设置的状态泄漏缺陷。"""

    tags.append(tag)
    return tags
