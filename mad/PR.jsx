if (plan.requires_retime_xml) {
    alert("旧版 PR 脚本不会保留变速。请直接导入歌紡ぎ导出的 Premiere Pro FCP7 XML。");
    return;
}
var folder = File($.fileName).parent;
var output = File(folder.fsName+"/MAD_"+new Date().getTime()+".prproj");
if (app.projects.numProjects) {
    alert("请保存并关闭 PR 中的工程后重试。");
    return;
}
app.newProject(output.fsName);
var project = app.project;
var bin = project.rootItem.createBin("Media");
var paths = [File(plan.audio).fsName];
for (var i=0; i<plan.sources.length; i++) paths.push(File(plan.sources[i].path).fsName);
project.importFiles(paths,true,bin,false);
var media = {};
for (i=0; i<bin.children.numItems; i++) {
    var item = bin.children[i];
    if (item.isOffline()) throw Error(item.name);
    media[item.name] = item;
    if (/mp4$/i.test(item.name)) item.setOverrideFrameRate(24000/1001);
}
var first = media[File(plan.sources[0].path).name];
var seq = project.createNewSequenceFromClips("MAD CUT",[first],project.rootItem);
var track = seq.videoTracks[0];
var ticks = Number(seq.timebase);
track.clips[0].remove(0,0);
seq.overwriteClip(media[File(plan.audio).name],"0",0,0);
function key(property,frame,value) {
    var time = new Time();
    time.ticks = String(frame*ticks);
    if (!property.isTimeVarying()) property.setTimeVarying(true);
    property.addKey(time);
    property.setValueAtKey(time,value,false);
}
for (i=0; i<plan.cuts.length; i++) {
    var c = plan.cuts[i];
    item = media[File(plan.sources[c.source].path).name];
    item.setInPoint(String(c.frame*ticks),4);
    item.setOutPoint(String((c.frame+c.length)*ticks),4);
    seq.overwriteClip(item,String(c.start*ticks),0,0);
    item.clearInPoint();
    item.clearOutPoint();
    var clip = track.clips[i];
    if (!clip || clip.duration.ticks!=String(c.length*ticks)) throw Error("Clip "+c.id);
    if (c.effect==="push") {
        var scale = clip.components[1].properties[1];
        for (var j=0; j<=8; j++) key(scale,c.frame+Math.round((c.length-1)*j/8),102-2*Math.cos(Math.PI*j/8));
    }
}
for (i=0; i<plan.marks.length; i++) seq.markers.createMarker(plan.marks[i][0]).name=plan.marks[i][1];
project.save();
