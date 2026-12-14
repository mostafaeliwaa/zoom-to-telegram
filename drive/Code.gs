// Runs in the user's own Google account as a web app. GitHub Actions calls it with a secret key
// to open one upload of a new MP4 into one fixed folder. It cannot read, change, delete or share files.
var KEY = "__KEY__";
var FOLDER_ID = "__FOLDER__";
var MAX_BYTES = 3 * 1024 * 1024 * 1024;

function doPost(e) {
  var out;
  try {
    out = handle(JSON.parse(e.postData.contents));
  } catch (err) {
    out = { error: "bad request or Drive error" };
  }
  return ContentService.createTextOutput(JSON.stringify(out)).setMimeType(ContentService.MimeType.JSON);
}

function handle(req) {
  if (KEY.length < 40) return { error: "not set up" };
  if (typeof req.key !== "string" || digest(req.key) !== digest(KEY)) return { error: "wrong key" };
  var folder = DriveApp.getFolderById(FOLDER_ID);
  if (req.action === "ping") {
    // Opens an upload without sending anything, so no file is made: tests the Drive permission.
    var test = openUpload("test.mp4", 1);
    return test.ok ? { ok: true, folder: folder.getName() } : test;
  }
  if (req.action !== "upload") return { error: "unknown action" };
  if (typeof req.name !== "string" || !/^[^\/\\\x00-\x1f]{1,100}\.mp4$/.test(req.name)) return { error: "bad name" };
  if (typeof req.size !== "number" || !(req.size > 0 && req.size <= MAX_BYTES)) return { error: "bad size" };
  var same = folder.getFilesByName(req.name);
  while (same.hasNext()) if (!same.next().isTrashed()) return { error: "exists" };
  return openUpload(req.name, req.size);
}

function openUpload(name, size) {
  var r = UrlFetchApp.fetch(
    "https://www.googleapis.com/upload/drive/v3/files?uploadType=resumable&fields=id,name,size,md5Checksum", {
      method: "post",
      contentType: "application/json; charset=UTF-8",
      headers: {
        Authorization: "Bearer " + ScriptApp.getOAuthToken(),
        "X-Upload-Content-Type": "video/mp4",
        "X-Upload-Content-Length": String(size)
      },
      payload: JSON.stringify({ name: name, parents: [FOLDER_ID], mimeType: "video/mp4" }),
      muteHttpExceptions: true
    });
  var h = r.getHeaders();
  var url = h.Location || h.location;
  if (r.getResponseCode() !== 200 || !url) return { error: "Drive answered " + r.getResponseCode() };
  return { ok: true, upload_url: url };
}

function digest(s) {
  return Utilities.base64Encode(Utilities.computeDigest(Utilities.DigestAlgorithm.SHA_256, s, Utilities.Charset.UTF_8));
}
