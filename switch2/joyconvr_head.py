"""
Camera pela cabeca (webcam).

PRIVACIDADE (importante):
  * a camera so liga quando a pessoa aperta "Ligar" na aba Cabeca, depois de dar permissao;
  * cada imagem da camera e analisada NA MEMORIA e jogada fora na hora -- nada e salvo;
  * nada vai para a internet: o unico envio e o angulo da cabeca (dois numeros) para o driver
    do SteamVR, no proprio computador (127.0.0.1);
  * a janela nunca mostra a imagem da camera, so os pontos do rosto que o programa encontrou.

Como funciona: o MediaPipe (Google, roda no PC) acha 478 pontos do rosto e para onde a cabeca
esta virada. A visao do jogo gira MAIS que a cabeca (multiplicador), para a pessoa continuar
olhando o monitor.
"""

import math
import os
import socket
import struct
import sys
import threading
import time

import joyconvr_switch2 as bridge

DEFAULTS = {
    "consent": False,       # a pessoa ja aceitou o aviso de privacidade
    "enabled": False,       # ligar sozinho ao abrir a janela
    "camera": 0,
    "yaw_mult": 3.0,        # 10 graus de cabeca -> 30 graus de visao
    "pitch_mult": 2.0,
    "deadzone": 3.0,        # graus de cabeca ignorados perto do centro
    "smooth": 0.5,          # 0 = sem suavizar, 0.9 = bem suave (mais lento)
    "pitch_on": True,       # tambem olhar para cima/baixo
    "invert_yaw": False,
    "invert_pitch": False,
    "head_view": True,      # virar a visao do jogo com a cabeca
    "vrchat": False,        # mandar olhos e boca para o VRChat (OSC)
    "hands": False,         # EXPERIMENTAL: maos pela webcam (posicao + gestos)
    "hand_gestures": False, # mao fechada = segurar, pinca = gatilho (segurando o Joy-Con confunde)
    "hands_full": False,    # tambem mexer a mao pros lados/cima pela camera (so o esticar por padrao)
    "hand_scale": 1.5,      # quanto a mao do jogo anda em relacao a sua
    "hands_swap": False,    # se a webcam confundir as maos
}

VRCHAT_ADDR = ("127.0.0.1", 9000)     # porta padrao do OSC do VRChat (no proprio PC)
# prefixos usados pelos avatares com face tracking (VRCFaceTracking); mandamos nos dois
FT_PREFIXES = ("/avatar/parameters/v2/", "/avatar/parameters/FT/v2/")


def osc(address, *values):
    """Monta uma mensagem OSC simples (so numeros float)."""
    def pad(b):
        return b + bytes(4 - len(b) % 4)
    msg = pad(address.encode("ascii")) + pad(("," + "f" * len(values)).encode("ascii"))
    for v in values:
        msg += struct.pack(">f", float(v))
    return msg


def clamp01(v):
    return 0.0 if v < 0 else (1.0 if v > 1 else v)


def settings():
    h = bridge.SETTINGS.setdefault("head", {})
    for k, v in DEFAULTS.items():
        h.setdefault(k, v)
    return h


def model_path(name="face_landmarker.task"):
    base = getattr(sys, "_MEIPASS", os.path.dirname(os.path.abspath(__file__)))
    return os.path.join(base, "models", name)


class HeadTracker:
    TARGET_FPS = 20          # suficiente para a visao e deixa CPU para o jogo

    def __init__(self):
        self.lock = threading.Lock()
        self.thread = None
        self.stop_flag = threading.Event()
        self.points = []         # [(x, y)] 0..1, do ultimo rosto encontrado (para desenhar)
        self.head = (0.0, 0.0)   # graus da cabeca (relativo ao centro)
        self.view = (0.0, 0.0)   # graus da visao enviados ao driver
        self.fps = 0.0
        self.status = "desligada"
        self.base = None
        self.out = [0.0, 0.0]
        self.recenter_flag = False
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.expr = {"olhos": 0.0, "boca": 0.0, "sorriso": 0.0}   # para os indicadores da aba
        self.blink_base = 0.3
        self.hand_points = []        # pontos das maos (para desenhar)
        self.hand_info = {}
        self.hand_base = {}          # posicao neutra de cada mao (zerada no toque do Captura)
        self.hand_size = {}          # tamanho suavizado de cada mao
        self.hand_recenter = False

    # --- controle
    def running(self):
        return self.thread is not None and self.thread.is_alive()

    def start(self):
        if self.running():
            return
        self.stop_flag.clear()
        self.base = None
        self.thread = threading.Thread(target=self._run, daemon=True)
        self.thread.start()

    def stop(self):
        self.stop_flag.set()

    def recenter(self):
        self.recenter_flag = True
        self.hand_recenter = True

    def snapshot(self):
        with self.lock:
            return list(self.points), self.head, self.view, self.fps, self.status

    def hands_snapshot(self):
        with self.lock:
            return [list(h) for h in self.hand_points], dict(self.hand_info)

    # --- maos (experimental)
    def _hands(self, res):
        """Posicao de cada mao (pra frente/tras pelo tamanho na imagem) e gestos -> driver."""
        cfg = settings()
        now = time.perf_counter()
        found = []
        for pts, hd in zip(res.hand_landmarks or [], res.handedness or []):
            # tamanho da palma: o maior lado do "triangulo" pulso / base do indicador / base do
            # mindinho. Usar o maior lado deixa a medida estavel quando a mao gira (segurando o
            # Joy-Con a palma fica de lado) e quando os dedos fecham.
            def d(a, b):
                return math.hypot(pts[a].x - pts[b].x, pts[a].y - pts[b].y)
            size = max(d(0, 5), d(0, 17), d(5, 17), d(0, 9))
            if size < 0.02:
                continue
            cx = (pts[0].x + pts[5].x + pts[9].x + pts[17].x) / 4
            cy = (pts[0].y + pts[5].y + pts[9].y + pts[17].y) / 4
            palm = d(0, 9) or size
            fingers = sum(math.hypot(pts[i].x - pts[0].x, pts[i].y - pts[0].y) for i in (8, 12, 16, 20)) / 4 / palm
            pinch = d(4, 8) / palm
            # o MediaPipe imagina a imagem espelhada; a webcam manda sem espelhar
            guess = 1 if hd[0].category_name == "Left" else 0
            found.append([guess, cx, cy, size, fingers, pinch, [(p.x, p.y) for p in pts]])
        # com as duas maos na imagem, a posicao decide (mais confiavel que o palpite do rastreador):
        # imagem sem espelho -> a mao mais a ESQUERDA da imagem e a mao DIREITA da pessoa
        if len(found) == 2:
            found.sort(key=lambda f: f[1])
            found[0][0], found[1][0] = 1, 0
        seen = {}
        drawn = []
        for f in found:
            hand = 1 - f[0] if cfg.get("hands_swap") else f[0]
            seen[hand] = tuple(f[1:6])
            drawn.append(f[6])
        if self.hand_recenter:
            self.hand_base = {}
            self.hand_size = {}
            self.hand_recenter = False
        scale = float(cfg.get("hand_scale", 1.5))
        gestures = bool(cfg.get("hand_gestures", True))
        full = bool(cfg.get("hands_full", False))
        pkt = bytearray(b"JVRP\x01")
        info = {}
        for hand in (0, 1):
            if hand not in seen:
                pkt += bytes(21)
                continue
            cx, cy, size, fingers, pinch = seen[hand]
            # suaviza o tamanho (a medida treme um pouco de uma imagem para outra)
            prev = self.hand_size.get(hand, size)
            size = prev + (size - prev) * 0.35
            self.hand_size[hand] = size
            base = self.hand_base.setdefault(hand, (cx, cy, size))   # primeira vez = posicao normal
            ratio = size / base[2]
            forward = 0.6 * (1 - 1 / max(ratio, 0.3)) * scale         # mao maior na imagem = mais perto da tela
            if abs(forward) < 0.03:                                   # ignora mexidinhas de menos de 3 cm
                forward = 0.0
            right = (base[0] - cx) * 0.8 * scale if full else 0.0     # imagem sem espelho: x menor = direita
            up = (base[1] - cy) * 0.6 * scale if full else 0.0
            grip = max(0.0, min(1.0, (1.45 - fingers) / 0.45)) if gestures else 0.0
            pinch_v = max(0.0, min(1.0, (0.35 - pinch) / 0.2)) if gestures else 0.0
            pkt += b"\x01" + struct.pack("<5f", right, up, forward, grip, pinch_v)
            info[hand] = {"frente": forward, "fechada": grip, "pinca": pinch_v, "t": now}
        try:
            self.sock.sendto(bytes(pkt), bridge.DRIVER_ADDR)
        except OSError:
            pass
        self._set(hand_points=drawn, hand_info=info)

    def expressions(self):
        with self.lock:
            return dict(self.expr)

    # --- trabalho
    def _set(self, **kw):
        with self.lock:
            for k, v in kw.items():
                setattr(self, k, v)

    def _run(self):
        self._set(status="ligando a câmera...")
        try:
            import cv2
            import numpy as np
            import mediapipe as mp
            from mediapipe.tasks import python as mpp
            from mediapipe.tasks.python import vision
        except Exception as e:  # noqa: BLE001
            self._set(status=f"erro carregando o rastreador: {e}")
            return
        cfg = settings()
        cap = cv2.VideoCapture(int(cfg.get("camera", 0)), cv2.CAP_DSHOW)
        if not cap.isOpened():
            self._set(status="não achei a webcam (veja se outro programa está usando)")
            return
        cap.set(cv2.CAP_PROP_FRAME_WIDTH, 640)
        cap.set(cv2.CAP_PROP_FRAME_HEIGHT, 480)
        try:
            opts = vision.FaceLandmarkerOptions(
                base_options=mpp.BaseOptions(model_asset_path=model_path()),
                running_mode=vision.RunningMode.VIDEO, num_faces=1,
                output_facial_transformation_matrixes=True, output_face_blendshapes=True)
            lm = vision.FaceLandmarker.create_from_options(opts)
        except Exception as e:  # noqa: BLE001
            cap.release()
            self._set(status=f"erro no rastreador: {e}")
            return
        self._set(status="procurando seu rosto...")
        hand_lm = None
        t0 = time.perf_counter()
        last_ts = -1
        frames, fps_t = 0, time.perf_counter()
        lost_since = None
        try:
            while not self.stop_flag.is_set():
                loop_start = time.perf_counter()
                ok, frame = cap.read()
                if not ok:
                    self._set(status="a webcam parou de mandar imagem")
                    time.sleep(0.2)
                    continue
                rgb = cv2.cvtColor(frame, cv2.COLOR_BGR2RGB)
                del frame                              # a imagem nao fica guardada
                ts = int((time.perf_counter() - t0) * 1000)
                if ts <= last_ts:
                    ts = last_ts + 1
                last_ts = ts
                mp_img = mp.Image(image_format=mp.ImageFormat.SRGB, data=np.ascontiguousarray(rgb))
                res = lm.detect_for_video(mp_img, ts)
                if settings().get("hands"):
                    if hand_lm is None:
                        try:
                            hopts = vision.HandLandmarkerOptions(
                                base_options=mpp.BaseOptions(model_asset_path=model_path("hand_landmarker.task")),
                                running_mode=vision.RunningMode.VIDEO, num_hands=2,
                                min_hand_detection_confidence=0.5, min_tracking_confidence=0.4)
                            hand_lm = vision.HandLandmarker.create_from_options(hopts)
                        except Exception as e:  # noqa: BLE001
                            self._set(status=f"erro no rastreador de mãos: {e}")
                    if hand_lm is not None:
                        self._hands(hand_lm.detect_for_video(mp_img, ts))
                elif self.hand_points:
                    self._set(hand_points=[])
                del rgb, mp_img
                frames += 1
                if time.perf_counter() - fps_t >= 1.0:
                    self._set(fps=frames / (time.perf_counter() - fps_t))
                    frames, fps_t = 0, time.perf_counter()
                if res.face_landmarks and res.facial_transformation_matrixes:
                    lost_since = None
                    R = np.array(res.facial_transformation_matrixes[0])[:3, :3]
                    yaw = math.degrees(math.atan2(R[0, 2], R[2, 2]))      # + = pessoa virou para a esquerda
                    pitch = math.degrees(math.asin(max(-1.0, min(1.0, R[1, 2]))))  # + = olhou para cima
                    pts = [(p.x, p.y) for p in res.face_landmarks[0]]
                    self._update_view(yaw, pitch)
                    if res.face_blendshapes:
                        self._face(res.face_blendshapes[0])
                    self._set(points=pts, status="rastreando ✓")
                else:
                    if lost_since is None:
                        lost_since = time.perf_counter()
                    if time.perf_counter() - lost_since > 0.5:
                        self._set(points=[], status="não estou vendo seu rosto")
                spare = 1.0 / self.TARGET_FPS - (time.perf_counter() - loop_start)
                if spare > 0:
                    time.sleep(spare)
        finally:
            cap.release()
            lm.close()
            self._set(points=[], status="desligada", fps=0.0)

    def _update_view(self, yaw, pitch):
        cfg = settings()
        if cfg.get("invert_yaw"):
            yaw = -yaw
        if cfg.get("invert_pitch"):
            pitch = -pitch
        if self.base is None or self.recenter_flag:
            self.base = (yaw, pitch)
            self.recenter_flag = False
            self.out = [0.0, 0.0]
        rel = [yaw - self.base[0], pitch - self.base[1]]
        dz = float(cfg.get("deadzone", 3.0))
        target = []
        for i, v in enumerate(rel):
            v = math.copysign(max(0.0, abs(v) - dz), v)
            mult = float(cfg.get("yaw_mult" if i == 0 else "pitch_mult", 2.0))
            target.append(v * mult)
        if not cfg.get("pitch_on", True):
            target[1] = 0.0
        target[0] = max(-170.0, min(170.0, target[0]))
        target[1] = max(-75.0, min(75.0, target[1]))
        a = 1.0 - max(0.0, min(0.95, float(cfg.get("smooth", 0.5))))
        self.out = [self.out[i] + (target[i] - self.out[i]) * a for i in range(2)]
        self._set(head=(rel[0], rel[1]), view=(self.out[0], self.out[1]))
        if not cfg.get("head_view", True):
            return
        pkt = b"JVRK\x01" + struct.pack("<ff", math.radians(self.out[0]), math.radians(self.out[1]))
        try:
            self.sock.sendto(pkt, bridge.DRIVER_ADDR)
        except OSError:
            pass

    def _face(self, categories):
        """Expressoes do rosto -> indicadores da aba e (se ligado) VRChat."""
        b = {c.category_name: float(c.score) for c in categories}
        g = b.get
        blink_raw = (g("eyeBlinkLeft", 0) + g("eyeBlinkRight", 0)) / 2
        # o "olho aberto" de cada pessoa da um valor diferente: aprende o normal dela devagar
        if blink_raw < self.blink_base:
            self.blink_base = blink_raw
        else:
            self.blink_base += (blink_raw - self.blink_base) * 0.002

        def closed(raw):
            return clamp01((raw - self.blink_base - 0.08) / 0.4)

        eyes = closed(blink_raw)
        jaw = clamp01(g("jawOpen", 0) * 1.3)
        smile = clamp01((g("mouthSmileLeft", 0) + g("mouthSmileRight", 0)) / 2)
        with self.lock:
            self.expr = {"olhos": eyes, "boca": jaw, "sorriso": smile}
        if not settings().get("vrchat"):
            return
        # olhos: jeito oficial do VRChat (qualquer avatar). Pitch positivo = para BAIXO.
        right = (g("eyeLookInLeft", 0) + g("eyeLookOutRight", 0) - g("eyeLookOutLeft", 0) - g("eyeLookInRight", 0)) / 2
        down = (g("eyeLookDownLeft", 0) + g("eyeLookDownRight", 0) - g("eyeLookUpLeft", 0) - g("eyeLookUpRight", 0)) / 2
        msgs = [osc("/tracking/eye/EyesClosedAmount", eyes),
                osc("/tracking/eye/CenterPitchYaw", max(-30.0, min(30.0, down * 30)), max(-35.0, min(35.0, right * 35)))]
        # boca e rosto: parametros de avatar com face tracking (VRCFaceTracking v2)
        lid_l = (1 - closed(g("eyeBlinkLeft", 0))) * 0.75 + g("eyeWideLeft", 0) * 0.25
        lid_r = (1 - closed(g("eyeBlinkRight", 0))) * 0.75 + g("eyeWideRight", 0) * 0.25
        params = {
            "JawOpen": jaw,
            "MouthClosed": g("mouthClose", 0),
            "MouthOpen": clamp01((g("mouthUpperUpLeft", 0) + g("mouthUpperUpRight", 0) +
                                  g("mouthLowerDownLeft", 0) + g("mouthLowerDownRight", 0)) / 4),
            "MouthSmileLeft": g("mouthSmileLeft", 0),
            "MouthSmileRight": g("mouthSmileRight", 0),
            "SmileFrownLeft": g("mouthSmileLeft", 0) - g("mouthFrownLeft", 0),
            "SmileFrownRight": g("mouthSmileRight", 0) - g("mouthFrownRight", 0),
            "SmileFrown": smile - (g("mouthFrownLeft", 0) + g("mouthFrownRight", 0)) / 2,
            "LipPucker": g("mouthPucker", 0),
            "LipFunnel": g("mouthFunnel", 0),
            "CheekPuffSuck": g("cheekPuff", 0),
            "EyeLidLeft": lid_l,
            "EyeLidRight": lid_r,
            "EyeLid": (lid_l + lid_r) / 2,
            "EyeSquintLeft": g("eyeSquintLeft", 0),
            "EyeSquintRight": g("eyeSquintRight", 0),
            "BrowInnerUp": g("browInnerUp", 0),
            "BrowOuterUp": (g("browOuterUpLeft", 0) + g("browOuterUpRight", 0)) / 2,
            "BrowDownLeft": g("browDownLeft", 0),
            "BrowDownRight": g("browDownRight", 0),
        }
        for name, value in params.items():
            for prefix in FT_PREFIXES:
                msgs.append(osc(prefix + name, value))
        for m in msgs:
            try:
                self.sock.sendto(m, VRCHAT_ADDR)
            except OSError:
                pass


TRACKER = HeadTracker()
