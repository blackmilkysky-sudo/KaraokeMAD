// Export active After Effects Comp back to Utatsumugi (歌紡ぎ) utatsumugi.timeline.v1 JSON.
// Usage in After Effects: File -> Scripts -> Run Script File...
(function () {
    var comp = app.project ? app.project.activeItem : null;
    if (!(comp instanceof CompItem)) {
        alert("请先选中要导出回 歌紡ぎ (Utatsumugi) 的合成（例如 CUT 或 MASTER）。");
        return;
    }

    // If MASTER contains a nested CUT comp, inspect CUT for video clips and MASTER for audio/markers
    var cutComp = comp;
    var masterComp = comp;
    for (var i = 1; i <= comp.numLayers; i++) {
        var lyr = comp.layer(i);
        if (lyr.source instanceof CompItem && lyr.source.name === "CUT") {
            cutComp = lyr.source;
            break;
        }
    }

    var rate = cutComp.frameRate || (24000 / 1001);
    var fpsNum = Math.abs(rate - 24000 / 1001) < 0.02 ? 24000 : Math.round(rate);
    var fpsDen = Math.abs(rate - 24000 / 1001) < 0.02 ? 1001 : 1;

    var videos = [];
    var videoMap = {};
    var clips = [];
    var audioTracks = [];
    var audiosMedia = [];
    var markers = [];

    function pad3(n) {
        var s = String(n);
        while (s.length < 3) s = "0" + s;
        return s;
    }

    function escapeJson(str) {
        return String(str)
            .replace(/\\/g, "\\\\")
            .replace(/"/g, '\\"')
            .replace(/\r/g, "\\r")
            .replace(/\n/g, "\\n");
    }

    function toJson(val) {
        if (val === null || val === undefined) return "null";
        if (typeof val === "number") return isFinite(val) ? String(val) : "0";
        if (typeof val === "boolean") return val ? "true" : "false";
        if (typeof val === "string") return '"' + escapeJson(val) + '"';
        if (val instanceof Array) {
            var arr = [];
            for (var k = 0; k < val.length; k++) arr.push(toJson(val[k]));
            return "[" + arr.join(",") + "]";
        }
        var pairs = [];
        for (var key in val) {
            if (val.hasOwnProperty(key)) {
                pairs.push('"' + escapeJson(key) + '":' + toJson(val[key]));
            }
        }
        return "{" + pairs.join(",") + "}";
    }

    // Collect video layers from cutComp (bottom to top)
    for (i = cutComp.numLayers; i >= 1; i--) {
        var outer = cutComp.layer(i);
        var vl = outer;
        var timing = String(outer.comment || "").split("|");
        var tagged = timing.length === 9 && timing[0] === "KM_DISSOLVE";
        if (tagged && outer.source instanceof CompItem && outer.source.numLayers === 2) {
            // Letterboxed or translucent shots dissolve as a unit over black.
            vl = outer.source.layer(1);
        }
        if (!vl.hasVideo || !(vl.source instanceof FootageItem) || !vl.source.file) continue;
        var sourceRate = vl.source.frameRate || rate;
        var fpath = vl.source.file.fsName.replace(/\\/g, "/");
        if (videoMap[fpath] === undefined) {
            videoMap[fpath] = videos.length;
            videos.push({
                id: "v" + (videos.length + 1),
                path: fpath,
                original: fpath,
                fps: sourceRate,
                width: vl.source.width,
                height: vl.source.height,
                duration_frames: Math.round((vl.source.duration || 0) * sourceRate),
                shots_json: ""
            });
        }
        var srcIdx = videoMap[fpath];
        var startF = Math.max(0, Math.round(outer.inPoint * rate));
        var endF = Math.max(startF + 1, Math.round(outer.outPoint * rate));
        var speed = 100 / vl.stretch;
        var sourceIn = (vl.inPoint - vl.startTime) * speed;
        if (vl.timeRemapEnabled) {
            var map = vl.property("ADBE Time Remapping");
            sourceIn = map.valueAtTime(vl.inPoint, false);
            if (tagged && map.numKeys >= 2)
                speed = (map.keyValue(2) - map.keyValue(1)) / (map.keyTime(2) - map.keyTime(1));
        }
        var srcInF = Math.max(0, Math.round(sourceIn * sourceRate));
        var effect = "cut";
        try {
            if (vl.scale.numKeys >= 2) effect = "push";
            else if (vl.opacity.numKeys >= 2) effect = "dissolve";
        } catch (e) {}
        // Never strip a generated handle from a manually re-trimmed layer.
        tagged = tagged && startF === Number(timing[1]) && Number(timing[2]) > 0 &&
            endF === startF + Number(timing[2]) + Number(timing[3]);
        if (tagged) {
            endF = startF + Number(timing[2]);
            effect = timing[6];
        }

        clips.push({
            id: "c" + pad3(clips.length + 1),
            shot: "custom",
            source: srcIdx,
            media_id: videos[srcIdx].id,
            start: startF,
            length: endF - startF,
            frame: srcInF,
            effect: effect,
            effect_params: {},
            transition_in: tagged ? Number(timing[4]) : 0,
            transition_out: tagged ? Number(timing[5]) : 0,
            scale: tagged ? Number(timing[7]) : 100.0,
            opacity: tagged ? Number(timing[8]) : 1.0,
            speed: speed > 0 ? Math.round(speed * 1000000) / 1000000 : 1,
            lyric: vl.name || "",
            note: "from_ae",
            locked: false
        });
    }
    clips.sort(function (a, b) { return a.start - b.start; });

    // Collect audio layers from masterComp
    for (i = 1; i <= masterComp.numLayers; i++) {
        var al = masterComp.layer(i);
        if (!al.hasAudio || !(al.source instanceof FootageItem) || !al.source.file) continue;
        var apath = al.source.file.fsName.replace(/\\/g, "/");
        var aid = "A" + (audioTracks.length + 1);
        var gainDb = 0.0;
        try {
            var lv = al.audio.audioLevels.value;
            if (lv && lv.length) gainDb = lv[0];
        } catch (e) {}
        audioTracks.push({
            id: aid,
            name: al.name || aid,
            role: audioTracks.length === 0 ? "main" : "aux",
            path: apath,
            original: apath,
            offset_sec: Math.round(al.inPoint * 10000) / 10000,
            source_in_sec: Math.round(Math.max(0, al.inPoint - al.startTime) * 10000) / 10000,
            duration_sec: Math.round(Math.min(al.source.duration, al.outPoint - al.startTime) * 10000) / 10000,
            gain_db: Math.round(gainDb * 100) / 100,
            mute: !al.audioEnabled,
            solo: !!al.solo,
            lufs: null,
            true_peak_dbtp: null,
            sync_confidence: null
        });
        audiosMedia.push({
            id: "m_" + aid.toLowerCase(),
            path: apath,
            original: apath,
            sample_rate: 48000,
            channels: 2,
            duration_sec: Math.round((al.source.duration || masterComp.duration) * 10000) / 10000
        });
    }

    // Collect comp markers
    try {
        var mp = masterComp.markerProperty;
        for (i = 1; i <= mp.numKeys; i++) {
            var mv = mp.keyValue(i);
            markers.push({
                id: "m" + pad3(i),
                time: Math.round(mp.keyTime(i) * 1000) / 1000,
                duration: Math.round((mv.duration || 0) * 1000) / 1000,
                name: mv.comment || "",
                kind: "cue",
                color: "blue"
            });
        }
    } catch (e) {}

    var irObj = {
        schema: "utatsumugi.timeline.v1",
        name: masterComp.name,
        fps: { num: fpsNum, den: fpsDen },
        resolution: { width: cutComp.width, height: cutComp.height },
        sample_rate: 48000,
        duration_frames: Math.round(masterComp.duration * rate),
        duration_sec: Math.round(masterComp.duration * 10000) / 10000,
        bpm: 120.0,
        media: { videos: videos, audios: audiosMedia },
        tracks: {
            video: [{ id: "V1", name: "主视频轨", locked: false, muted: false, clips: clips }],
            audio: audioTracks
        },
        markers: markers,
        metadata: { source_format: "after_effects", library_json: "", lyrics_file: "" }
    };

    var outFile = File.saveDialog("导出 歌紡ぎ (Utatsumugi) 工程 JSON", "*.json");
    if (!outFile) return;
    outFile.encoding = "UTF-8";
    outFile.open("w");
    outFile.write(toJson(irObj));
    outFile.close();
    alert("已导出 歌紡ぎ (Utatsumugi) 工程：" + outFile.fsName);
})();
