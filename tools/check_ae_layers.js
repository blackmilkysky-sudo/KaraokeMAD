// Test double for test_adobe_dissolve.py. Run only on the generated test JSX.
// Models linear keyframes and layer order, not AE decoding or rasterization.
const fs = require("node:fs");
const vm = require("node:vm");
const fps = 24000 / 1001;
let exported;

class Property {
    constructor(value) { this.value = value; this.keys = new Map(); }
    get numKeys() { return this.keys.size; }
    keyTime(k) { return [...this.keys.keys()].sort((a, b) => a - b)[k - 1]; }
    keyValue(k) { return this.keys.get(this.keyTime(k)); }
    removeKey(k) { this.keys.delete(this.keyTime(k)); }
    setInterpolationTypeAtKey() {}
    setValue(v) { this.value = v; }
    setValueAtTime(t, v) { this.keys.set(t, v); }
    valueAtTime(t) {
        if (!this.numKeys) return this.value;
        if (t <= this.keyTime(1)) return this.keyValue(1);
        for (let i = 2; i <= this.numKeys; i++) {
            if (t > this.keyTime(i)) continue;
            const a = this.keyTime(i - 1), b = this.keyTime(i);
            return this.keyValue(i - 1) + (this.keyValue(i) - this.keyValue(i - 1)) * (t - a) / (b - a);
        }
        return this.keyValue(this.numKeys);
    }
}

function File(fsName) { return {fsName, parent: {fsName: "."}}; }
File.saveDialog = () => ({open() {}, close() {}, write(s) { exported = JSON.parse(s); }});
class FootageItem {
    constructor(file) {
        Object.assign(this, {file, width: 1920, height: 1080, duration: 10, frameRate: fps, mainSource: {}});
    }
}
class CompItem {
    constructor(name, width, height, aspect, duration, frameRate) {
        Object.assign(this, {name, width, height, duration, frameRate});
        this.stack = [];
        this.markerProperty = new Property();
        this.layers = {
            add: source => {
                const map = new Property();
                const layer = {
                    source, opacity: new Property(100), scale: new Property([100, 100]),
                    audio: {audioLevels: new Property([0, 0])}, stretch: 100, startTime: 0,
                    hasVideo: !source.file?.fsName.endsWith(".wav"), hasAudio: !!source.file,
                    property(key) {
                        if (key !== "ADBE Time Remapping") throw Error(key);
                        if (!map.numKeys) {
                            map.setValueAtTime(this.startTime, 0);
                            map.setValueAtTime(this.startTime + source.duration, source.duration);
                        }
                        return map;
                    },
                };
                this.stack.unshift(layer);
                return layer;
            },
            addSolid: () => this.layers.add(new FootageItem(null)),
            addText: () => ({
                property() { return this; }, addProperty() { return this; },
                value: {resetCharStyle() {}}, setValue() {}, setValueAtTime() {},
                sourceRectAtTime: () => ({width: 10, height: 10, left: 0, top: 0}),
            }),
        };
    }
    layer(i) { return this.stack[i - 1]; }
    get numLayers() { return this.stack.length; }
    openInViewer() { project.activeItem = this; }
}
const project = {
    items: {addFolder: () => ({}), addComp: (...args) => new CompItem(...args)},
    importFile: ({file}) => new FootageItem(file), save() {},
};
const context = vm.createContext({
    app: {project, beginUndoGroup() {}, endUndoGroup() {}}, File, $: {}, FootageItem, CompItem,
    ImportOptions: function(file) { this.file = file; }, MarkerValue: function() {}, alert() {},
    Shape: function() {}, KeyframeInterpolationType: {}, ParagraphJustification: {}, MaskMode: {},
});
for (const path of [process.argv[2], "mad/AE_export_ir.jsx"]) {
    vm.runInContext(fs.readFileSync(path, "utf8"), context, {timeout: 3000});
}
const picture = project.activeItem.stack.find(l => l.source.name === "CUT");
if (picture.opacity.numKeys) throw Error("Unexpected fade over the whole edit");
const cut = picture.source;
const samples = Array.from({length: Math.round(project.activeItem.duration * fps)}, (_, frame) => {
    const t = frame / fps;
    return cut.stack.filter(l => l.inPoint <= t && t < l.outPoint).reverse().map(outer => {
        const l = outer.source instanceof CompItem ? outer.source.layer(1) : outer;
        const src = l.timeRemapEnabled ? l.property("ADBE Time Remapping").valueAtTime(t)
                                        : (t - l.startTime) * 100 / l.stretch;
        return {frame: Math.floor(src * l.source.frameRate + 1e-7), alpha: outer.opacity.valueAtTime(t) / 100};
    });
});
const master = project.activeItem;
const last = master.duration - 1 / master.frameRate;
const pictureTime = t => picture.timeRemapEnabled ? picture.property("ADBE Time Remapping").valueAtTime(t) : t;
process.stdout.write(JSON.stringify({samples, ir: exported,
    tail: [last - 2 / master.frameRate, last - 1 / master.frameRate, last].map(pictureTime)}));
