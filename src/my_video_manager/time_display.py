"""웹 대화상자와 네이티브 재생이 공유하는 시각 표시."""


def timestamp(seconds: float) -> str:
    milliseconds = round(seconds * 1000)
    hours, rest = divmod(milliseconds, 3600000)
    minutes, rest = divmod(rest, 60000)
    return f"{hours:02}:{minutes:02}:{rest / 1000:06.3f}"


def clock(seconds: float) -> str:
    """초 단위 시각(밀리초는 버린다). 재생 조작 줄과 진행 막대 미리보기처럼 눈으로 읽는 시각에 쓴다."""
    return timestamp(seconds).split('.')[0]
