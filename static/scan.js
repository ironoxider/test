// Scan page: read a barcode or QR code from the camera (live) or a photo, then look it up.
(function () {
  "use strict";
  const form = document.getElementById("scan-form"), box = document.getElementById("scan-code");
  const status = document.getElementById("scan-status");
  const camBtn = document.getElementById("scan-camera"), photo = document.getElementById("scan-photo");
  const videoBox = document.getElementById("scan-video-box"), video = document.getElementById("scan-video");
  let stream = null, timer = null, detector = null;
  box.select();  // the next scan replaces the last code
  box.addEventListener("focus", function () { box.select(); });

  function go(code) {
    box.value = code.trim();
    status.textContent = "Found " + box.value + "…";
    stop();
    form.submit();
  }
  async function getDetector() {
    if (detector !== null) return detector;
    detector = false;
    if ("BarcodeDetector" in window) {
      try {
        const formats = await window.BarcodeDetector.getSupportedFormats();
        if (formats.length) detector = new window.BarcodeDetector({ formats: formats });
      } catch (e) { /* not on this platform */ }
    }
    return detector;
  }
  function zxing(canvas) {
    const Z = window.ZXing;
    if (!Z) return null;
    const hints = new Map();
    hints.set(Z.DecodeHintType.TRY_HARDER, true);
    const reader = new Z.MultiFormatReader();
    reader.setHints(hints);
    try {
      return reader.decode(new Z.BinaryBitmap(new Z.HybridBinarizer(new Z.HTMLCanvasElementLuminanceSource(canvas)))).getText();
    } catch (e) { return null; }
  }
  function toCanvas(source, w, h, maxEdge) {
    const scale = Math.min(1, maxEdge / Math.max(w, h));
    const c = document.createElement("canvas");
    c.width = Math.round(w * scale); c.height = Math.round(h * scale);
    c.getContext("2d").drawImage(source, 0, 0, c.width, c.height);
    return c;
  }
  async function read(canvas) {
    const d = await getDetector();
    if (d) {
      try {
        const found = await d.detect(canvas);
        if (found.length) return found[0].rawValue;
      } catch (e) { /* fall back */ }
    }
    return zxing(canvas);
  }

  // Live camera: needs a secure page (this computer, or https).
  if (window.isSecureContext && navigator.mediaDevices && navigator.mediaDevices.getUserMedia) camBtn.hidden = false;
  camBtn.addEventListener("click", async function () {
    try {
      stream = await navigator.mediaDevices.getUserMedia({ video: { facingMode: "environment" } });
    } catch (e) {
      status.textContent = "The camera isn't available here; use “Take a photo” instead.";
      return;
    }
    video.srcObject = stream;
    await video.play();
    videoBox.hidden = false;
    status.textContent = "Point the camera at the barcode…";
    const tick = async function () {
      if (!stream) return;
      if (video.videoWidth) {
        const code = await read(toCanvas(video, video.videoWidth, video.videoHeight, 1280));
        if (code) return go(code);
      }
      timer = setTimeout(tick, 250);
    };
    tick();
  });
  function stop() {
    clearTimeout(timer);
    if (stream) stream.getTracks().forEach(function (t) { t.stop(); });
    stream = null;
    videoBox.hidden = true;
  }
  document.getElementById("scan-stop").addEventListener("click", function () { stop(); status.textContent = ""; });

  // A photo: works on any phone.
  photo.addEventListener("change", function () {
    const file = photo.files[0];
    if (!file) return;
    status.textContent = "Reading the barcode…";
    const img = new Image();
    img.onload = async function () {
      const full = toCanvas(img, img.naturalWidth, img.naturalHeight, 2000);
      let code = await read(full);
      // Barcodes are often small on a label: try horizontal strips too.
      for (let i = 0; !code && i < 4; i++) {
        const strip = document.createElement("canvas");
        strip.width = full.width; strip.height = Math.round(full.height * 2 / 5);
        strip.getContext("2d").drawImage(full, 0, -Math.round(full.height * i / 5));
        code = await read(strip);
      }
      URL.revokeObjectURL(img.src);
      if (code) go(code);
      else status.textContent = "No barcode found in that photo. Try closer, with the barcode level and in focus.";
    };
    img.src = URL.createObjectURL(file);
    photo.value = "";
  });
})();
