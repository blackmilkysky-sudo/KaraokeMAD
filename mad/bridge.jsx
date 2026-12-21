(function(){
    var script = File(File($.fileName).parent.fsName+"/PR.jsx");
    var message = new BridgeTalk();
    message.target = "premierepro";
    var uri = script.fullName.replace(/'/g, "%27");
    message.body = "try { $.evalFile(File('" + uri + "')); } catch(e) { alert(String(e)+' line '+e.line); }";
    if (!message.send()) alert("请打开 Premiere Pro 后重试。");
})();
