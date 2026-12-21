var folder = File($.fileName).parent;
var output = File(folder.fsName + "/MAD_" + new Date().getTime() + ".aep");
if (app.project && (app.project.numItems || app.project.file || app.project.dirty)) {
    alert("请先保存当前工作并新建空白 AE 项目，再运行本脚本。");
    return;
}
var project = app.project || app.newProject();
var rate = 24000/1001;
var duration = Math.round(plan.duration*60)/60;
var bin = project.items.addFolder("Media");
function loadMedia(path) {
    var source = project.importFile(new ImportOptions(File(path)));
    source.parentFolder = bin;
    return source;
}
var sources = [];
for (var i=0; i<plan.sources.length; i++) {
    var source = loadMedia(plan.sources[i].path);
    source.mainSource.conformFrameRate = rate;
    sources.push(source);
}
var cut = project.items.addComp("CUT",1920,1080,1,Math.ceil(duration*rate)/rate,rate);
var master = project.items.addComp("MASTER 60fps",1920,1080,1,duration,60);
cut.preserveNestedFrameRate = false;
for (i=plan.cuts.length-1; i>=0; i--) {
    var c = plan.cuts[i];
    var layer = cut.layers.add(sources[c.source]);
    layer.name = c.id + "   " + c.shot + "   " + c.lyric;
    layer.startTime = (c.start-c.frame)/rate;
    layer.inPoint = c.start/rate;
    layer.outPoint = i===plan.cuts.length-1 ? cut.duration : (c.start+c.length)/rate;
    if (c.effect==="push") {
        for (var j=0; j<=12; j++) {
            var scale = 102 - 2*Math.cos(Math.PI*j/12);
            layer.scale.setValueAtTime((c.start+c.length*j/12)/rate,[scale,scale]);
        }
        var blur = layer.property("ADBE Effect Parade").addProperty("ADBE Gaussian Blur 2");
        blur.property(3).setValue(true);
        blur.property(1).setValueAtTime(layer.inPoint,10);
        blur.property(1).setValueAtTime(layer.inPoint+0.24,0);
    }
}
master.layers.add(loadMedia(plan.audio));
var picture = master.layers.add(cut);
picture.opacity.setValueAtTime(0,0);
picture.opacity.setValueAtTime(0.5,100);
picture.opacity.setValueAtTime(duration-0.8,100);
picture.opacity.setValueAtTime(duration-1/60,0);
for (i=0; i<plan.marks.length; i++) {
    master.markerProperty.setValueAtTime(plan.marks[i][0],new MarkerValue(plan.marks[i][1]));
}
master.openInViewer();
project.save(output);
