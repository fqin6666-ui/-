#target photoshop
app.displayDialogs = DialogModes.NO;

var scriptFile = new File($.fileName);
var resultPath = scriptFile.parent.fsName + "/clear_generated_ps_layers_result.txt";

function writeResult(text) {
    var file = new File(resultPath);
    file.encoding = "UTF8";
    file.open("w");
    file.write(text);
    file.close();
}

function isGeneratedLayer(name) {
    name = String(name || "");
    return name.indexOf("BATCH_ROW") === 0 ||
        /^\d+_[FB]$/.test(name) ||
        /^\d+_[12]$/.test(name) ||
        name.indexOf("ROW2_") === 0 ||
        name.indexOf("ORDER_ROW2_") === 0;
}

function clearGenerated(container) {
    var removed = 0;
    for (var i = container.layers.length - 1; i >= 0; i--) {
        var layer = container.layers[i];
        if (layer.typename === "LayerSet") {
            removed += clearGenerated(layer);
        }
        if (isGeneratedLayer(layer.name)) {
            layer.remove();
            removed += 1;
        }
    }
    return removed;
}

try {
    if (app.documents.length < 1) {
        throw new Error("No Photoshop document is open.");
    }
    var doc = app.activeDocument;
    var removedCount = clearGenerated(doc);
    writeResult("ok=true\nremoved=" + removedCount + "\ndocument=" + doc.name + "\n");
} catch (e) {
    writeResult("ok=false\nerror=" + String(e) + "\nline=" + (e.line || "") + "\n");
}
