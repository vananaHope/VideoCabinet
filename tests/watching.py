from datetime import timedelta


def watch(core, video_id, end):
    core.playback.start(video_id, 0)
    core.playback.report(end)
    core.playback.end()


def watch_a_minute_later(core, video_id, end):
    core.now[0] += timedelta(minutes=1)
    watch(core, video_id, end)
