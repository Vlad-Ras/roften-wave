# Fall back to an idle/silent stream when Wave disconnects. The Christmas
# playlist is mounted read-only and disabled in an isolated test by default.
settings.log.stdout := true
settings.log.file := false
settings.frame.audio.samplerate := 44100
roften = blank()
christmass = if environment.get("RADIO_ENABLE_CHRISTMAS") == "1" then
  def next_track() =
    uri = string.trim(process.read(timeout=4., "python3 /app/select_track.py"))
    if uri == "" then
      null()
    else
      request.create(uri)
    end
  end
  mksafe(crossfade(duration=2., fade_in=2., fade_out=2., smart=false, request.dynamic(prefetch=3, retry_delay=2., next_track)))
else
  blank()
end
output.icecast(%mp3(bitrate=192, samplerate=44100, stereo=true),
  host="icecast", port=8000, user="fallback", password=environment.get("RADIO_FALLBACK_PASSWORD"),
  mount="/fallback/roften.mp3", name="Roften AutoDJ", public=false, roften)
output.icecast(%mp3(bitrate=192, samplerate=44100, stereo=true),
  host="icecast", port=8000, user="fallback", password=environment.get("RADIO_FALLBACK_PASSWORD"),
  mount="/fallback/christmass.mp3", name="Christmas AutoDJ", public=false, christmass)
