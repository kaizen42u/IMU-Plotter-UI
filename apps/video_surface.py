"""Draws camera frames on the graphics card, with the picture filter in a single pass."""

import ctypes
from functools import lru_cache

import numpy as np
from OpenGL import GL
from PySide6.QtCore import Qt, Signal
from PySide6.QtGui import QGuiApplication, QImage, QOpenGLContext, QPainter, QSurfaceFormat
from PySide6.QtMultimedia import QVideoFrame, QVideoFrameFormat
from PySide6.QtOpenGLWidgets import QOpenGLWidget

from auto_picture import Look

_VERTEX = """#version 130
out vec2 uv; uniform vec2 scale;
void main() {
    vec2 p = vec2(gl_VertexID == 1 ? 3.0 : -1.0, gl_VertexID == 2 ? 3.0 : -1.0);
    uv = vec2(p.x / scale.x * .5 + .5, .5 - p.y / scale.y * .5);
    gl_Position = vec4(p, 0.0, 1.0);
}"""
_FRAGMENT = """#version 130
in vec2 uv; out vec4 color;
uniform sampler2D luma, chroma, grid, veil;     // luma holds RGB when rgb_input
uniform bool rgb_input, enhance;
uniform vec2 px, range_; uniform vec4 matrix_;
uniform vec3 gain; uniform float red, black, white, local_, even, sharpen, lift;

vec3 fetch(vec2 p) {
    if (rgb_input) return texture(luma, p).rgb;
    float y = (texture(luma, p).r - range_.x) * range_.y;
    vec2 c = texture(chroma, p).rg - vec2(128.0 / 255.0);
    return vec3(y + matrix_.x * c.y, y - matrix_.y * c.x - matrix_.z * c.y, y + matrix_.w * c.x);
}
float light(vec2 p) {
    return rgb_input ? dot(texture(luma, p).rgb, vec3(.2126, .7152, .0722))
                     : (texture(luma, p).r - range_.x) * range_.y;
}
// The picture around p without crossing edges: smooth where it is dark and noisy, so that
// brightening does not bring up the grain, and no halo around bright things.
const vec2 ring[6] = vec2[6](vec2(2.0, .6), vec2(-1.6, 2.6), vec2(-2.4, -3.2), vec2(3.4, -3.4), vec2(5.2, 3.6), vec2(-6.4, 1.2));
vec4 calm(vec2 p, vec3 c, float y) {
    vec4 sum = vec4(c, y); float n = 1.0, near = .02 + .25 * y;
    for (int i = 0; i < 6; i++) {
        vec3 d = clamp(fetch(p + px * ring[i]), 0.0, 1.0);
        float l = dot(d, vec3(.2126, .7152, .0722)), w = (l - y) / near;
        w = 1.0 / (1.0 + w * w * w * w); sum += w * vec4(d, l); n += w;
    }
    return sum / n;
}
void main() {
    if (uv.x < 0.0 || uv.y < 0.0 || uv.x > 1.0 || uv.y > 1.0) { color = vec4(0, 0, 0, 1); return; }
    vec3 c = clamp(fetch(uv), 0.0, 1.0);
    if (enhance) {
        float y = light(uv);
        float around = (light(uv + vec2(px.x, 0)) + light(uv - vec2(px.x, 0))
                      + light(uv + vec2(0, px.y)) + light(uv - vec2(0, px.y))) * .25;
        float edge = y - around;
        edge = sign(edge) * max(0.0, abs(edge) - .008);          // leave noise alone
        vec4 base = y < .3 ? calm(uv, c, y) : vec4(c, y);    // bright parts need none, and it takes time
        float dark = lift > 0.0 ? 1.0 - smoothstep(.04, .22, base.w) : 0.0;
        c = mix(c, base.rgb, .8 * dark);
        edge *= 1.0 - .7 * dark;
        float haze = texture(veil, uv).r;
        c = max(c - haze, 0.0) / (1.0 - haze);
        y = max(y - haze, 0.0) / (1.0 - haze);
        float b = max(base.w - haze, 0.0) / (1.0 - haze);
        c.r += red * (1.0 - c.r) * c.g;
        c *= gain;
        c = (c - black) / (white - black);
        float tone = clamp(y, 0.0, 1.0);
        float room = 4.0 * tone * (1.0 - tone);                  // protects black and white
        float area = max(texture(grid, uv).r - haze, 0.0) / (1.0 - haze);
        c *= clamp(pow(.45 / max(area, .06), even), .87, 1.25);
        float up = (1.0 + lift) / (1.0 + lift * min(1.0, b * 2.2));   // dark parts up, bright ones stay
        c = mix(vec3(dot(c, vec3(.2126, .7152, .0722))), c, mix(1.0, .45, dark)) * up;   // colour down there is mostly noise
        c += local_ * room * (y - area) + clamp(sharpen * 2.0 * edge, -.12, .12);
    }
    color = vec4(clamp(c, 0.0, 1.0), 1.0);
}"""
_BT709 = (1.5748, .1873, .4681, 1.8556)
_BT601 = (1.402, .3441, .7141, 1.772)


@lru_cache
def graphics_ok() -> bool:
    """Whether OpenGL 3 works here (not over some remote desktops, or in tests)."""
    if QGuiApplication.platformName() in ("offscreen", "minimal"):
        return False
    context = QOpenGLContext()
    return context.create() and context.format().majorVersion() >= 3 and not context.isOpenGLES()


class VideoSurface(QOpenGLWidget):
    """*overlay(painter)* draws on top. Emits failed if this PC's graphics can't do it."""

    failed = Signal(str)

    def __init__(self, parent, overlay) -> None:
        super().__init__(parent)
        fmt = QSurfaceFormat.defaultFormat()
        fmt.setSwapInterval(0)       # show a frame as soon as it is there
        self.setFormat(fmt)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        self._overlay = overlay
        self._frame: QVideoFrame | None = None
        self._new = False
        self._program = None
        self._sizes: dict[int, tuple] = {}
        self._video = None           # (width, height, rgb, range, matrix)
        self.look: Look | None = None
        self._broken = False

    def set_frame(self, frame) -> None:
        self._frame, self._new = frame, frame is not None
        if frame is None:
            self._video = None

    # ------------------------------------------------------------------
    def initializeGL(self) -> None:
        self._sizes.clear()
        self._new = self._frame is not None
        try:
            self._program = self._build()
            self._textures = [int(t) for t in GL.glGenTextures(4)]
            self._vao = GL.glGenVertexArrays(1)
            self._at = {n: GL.glGetUniformLocation(self._program, n) for n in (
                "scale", "luma", "chroma", "grid", "veil", "rgb_input", "enhance", "px", "range_", "matrix_",
                "gain", "red", "black", "white", "local_", "even",
                "sharpen", "lift")}
        except Exception as e:   # noqa: BLE001 — any driver trouble means: use the plain painter
            self._fail(e)

    @staticmethod
    def _build() -> int:
        program = GL.glCreateProgram()
        for kind, text in ((GL.GL_VERTEX_SHADER, _VERTEX), (GL.GL_FRAGMENT_SHADER, _FRAGMENT)):
            shader = GL.glCreateShader(kind)
            GL.glShaderSource(shader, text)
            GL.glCompileShader(shader)
            if not GL.glGetShaderiv(shader, GL.GL_COMPILE_STATUS):
                raise RuntimeError(GL.glGetShaderInfoLog(shader))
            GL.glAttachShader(program, shader)
            GL.glDeleteShader(shader)
        GL.glLinkProgram(program)
        if not GL.glGetProgramiv(program, GL.GL_LINK_STATUS):
            raise RuntimeError(GL.glGetProgramInfoLog(program))
        return program

    def _fail(self, error) -> None:
        if not self._broken:
            self._broken = True
            self.failed.emit(str(error)[:200])

    def paintGL(self) -> None:
        if not self._broken:
            try:
                GL.glClearColor(0, 0, 0, 1)
                GL.glClear(GL.GL_COLOR_BUFFER_BIT)
                if self._new:
                    self._new = False
                    self._upload_frame(self._frame)
                if self._video is not None:
                    self._draw()
            except Exception as e:   # noqa: BLE001
                self._fail(e)
        painter = QPainter(self)
        self._overlay(painter)
        painter.end()

    # ------------------------------------------------------------------
    def _upload(self, unit: int, data, w: int, h: int, stride: int, kind: str) -> None:
        inner, fmt, typ, size = {
            "r": (GL.GL_R8, GL.GL_RED, GL.GL_UNSIGNED_BYTE, 1),
            "rg": (GL.GL_RG8, GL.GL_RG, GL.GL_UNSIGNED_BYTE, 2),
            "rgb": (GL.GL_RGBA8, GL.GL_BGRA, GL.GL_UNSIGNED_BYTE, 4),
            "f": (GL.GL_R16F, GL.GL_RED, GL.GL_FLOAT, 4)}[kind]
        GL.glActiveTexture(GL.GL_TEXTURE0 + unit)
        GL.glBindTexture(GL.GL_TEXTURE_2D, self._textures[unit])
        GL.glPixelStorei(GL.GL_UNPACK_ALIGNMENT, 1)
        GL.glPixelStorei(GL.GL_UNPACK_ROW_LENGTH, stride // size)
        if self._sizes.get(unit) != (w, h, kind):
            for what, value in ((GL.GL_TEXTURE_MIN_FILTER, GL.GL_LINEAR), (GL.GL_TEXTURE_MAG_FILTER, GL.GL_LINEAR),
                                (GL.GL_TEXTURE_WRAP_S, GL.GL_CLAMP_TO_EDGE), (GL.GL_TEXTURE_WRAP_T, GL.GL_CLAMP_TO_EDGE)):
                GL.glTexParameteri(GL.GL_TEXTURE_2D, what, value)
            GL.glTexImage2D(GL.GL_TEXTURE_2D, 0, inner, w, h, 0, fmt, typ, None)
            self._sizes[unit] = (w, h, kind)
        pointer = data.ctypes.data_as(ctypes.c_void_p)
        GL.glTexSubImage2D(GL.GL_TEXTURE_2D, 0, 0, 0, w, h, fmt, typ, pointer)
        GL.glPixelStorei(GL.GL_UNPACK_ROW_LENGTH, 0)
        GL.glPixelStorei(GL.GL_UNPACK_ALIGNMENT, 4)   # QPainter uploads its letters with these

    def _upload_frame(self, frame: QVideoFrame) -> None:
        w, h = frame.width(), frame.height()
        if (frame.pixelFormat() == QVideoFrameFormat.PixelFormat.Format_NV12
                and frame.map(QVideoFrame.MapMode.ReadOnly)):
            try:
                for unit, rows, cols, kind in ((0, h, w, "r"), (1, h // 2, w // 2, "rg")):
                    data = np.frombuffer(frame.bits(unit), np.uint8)
                    self._upload(unit, data, cols, rows, frame.bytesPerLine(unit), kind)
            finally:
                frame.unmap()
            surface = frame.surfaceFormat()
            full = surface.colorRange() == QVideoFrameFormat.ColorRange.ColorRange_Full
            space = surface.colorSpace()
            old = space == QVideoFrameFormat.ColorSpace.ColorSpace_BT601 or (
                space == QVideoFrameFormat.ColorSpace.ColorSpace_Undefined and h <= 576)
            scale = 1.0 if full else 255 / 224
            self._video = (w, h, False, (0.0, 1.0) if full else (16 / 255, 255 / 219),
                           tuple(c * scale for c in (_BT601 if old else _BT709)))
            return
        image = frame.toImage()
        if image.isNull():
            return
        image = image.convertToFormat(QImage.Format.Format_RGB32)
        self._upload(0, np.frombuffer(image.constBits(), np.uint8), image.width(), image.height(),
                     image.bytesPerLine(), "rgb")
        self._video = (image.width(), image.height(), True, (0.0, 1.0), _BT709)

    def _draw(self) -> None:
        w, h, rgb, range_, matrix = self._video
        ratio = self.devicePixelRatio()
        view_w, view_h = round(self.width() * ratio), round(self.height() * ratio)
        fit = min(view_w / w, view_h / h)
        at, look = self._at, self.look
        GL.glViewport(0, 0, view_w, view_h)
        GL.glDisable(GL.GL_BLEND)
        GL.glDisable(GL.GL_DEPTH_TEST)
        if look is not None:
            g = np.ascontiguousarray(look.grid, np.float32)
            self._upload(2, g, g.shape[1], g.shape[0], g.strides[0], "f")
            g = np.ascontiguousarray(look.veil, np.float32)
            self._upload(3, g, g.shape[1], g.shape[0], g.strides[0], "f")
        GL.glUseProgram(self._program)
        for unit, name in enumerate(("luma", "chroma", "grid", "veil")):
            GL.glActiveTexture(GL.GL_TEXTURE0 + unit)
            GL.glBindTexture(GL.GL_TEXTURE_2D, self._textures[unit])
            GL.glUniform1i(at[name], unit)
        GL.glUniform2f(at["scale"], w * fit / view_w, h * fit / view_h)
        GL.glUniform1i(at["rgb_input"], rgb)
        GL.glUniform1i(at["enhance"], look is not None)
        GL.glUniform2f(at["px"], 1 / w, 1 / h)
        if look is not None and range_[0]:
            black = 16 * (1 - look.deep)
            range_ = (black / 255, 255 / (235 - black))
        GL.glUniform2f(at["range_"], *range_)
        GL.glUniform4f(at["matrix_"], *matrix)
        if look is not None:
            GL.glUniform3f(at["gain"], *(float(x) for x in look.gain))
            for name, value in (("red", look.red), ("black", look.black), ("white", look.white),
                                ("local_", look.local), ("even", look.even), ("lift", look.lift), ("sharpen", look.sharpen)):
                GL.glUniform1f(at[name], float(value))
        GL.glBindVertexArray(self._vao)
        GL.glDrawArrays(GL.GL_TRIANGLES, 0, 3)
        GL.glBindVertexArray(0)
        GL.glUseProgram(0)
        for unit in (3, 2, 1, 0):
            GL.glActiveTexture(GL.GL_TEXTURE0 + unit)
            GL.glBindTexture(GL.GL_TEXTURE_2D, 0)
