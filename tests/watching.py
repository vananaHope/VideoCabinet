def watch(core, video_id, end):
    core.playback.start(video_id, 0)
    core.playback.report(end)
    core.playback.end()
