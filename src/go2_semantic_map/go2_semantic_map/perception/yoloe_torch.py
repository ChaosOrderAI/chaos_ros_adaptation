"""PyTorch 2D perception backends for offline Orin prototyping: YOLOE-seg + MobileCLIP/SigLIP."""

from __future__ import annotations

from typing import Sequence

import cv2
import numpy as np

from .base import Detection2D, PerceptionBackend, VocabConfig


class YoloeSegBackend(PerceptionBackend):
    """Open-vocabulary + fixed-class 2D instance segmentation using Ultralytics YOLOE / YOLO-seg."""

    def __init__(
        self,
        vocab: VocabConfig,
        model_path: str = "yoloe-11m-seg.pt",
        conf: float = 0.30,
        iou: float = 0.50,
        imgsz: int = 640,
        device: str | None = None,
    ) -> None:
        import torch
        from ultralytics import YOLO, YOLOE

        self.vocab = vocab
        self.model_path = model_path
        self.conf = float(conf)
        self.iou = float(iou)
        self.imgsz = int(imgsz)
        self.device = device or ("cuda:0" if torch.cuda.is_available() else "cpu")
        self.half = self.device.startswith("cuda")

        self._is_yoloe = "yoloe" in model_path.lower()
        self.model = YOLOE(model_path) if self._is_yoloe else YOLO(model_path)
        self.model.to(self.device)
        if self._is_yoloe:
            self.update_vocab(vocab)

    def update_vocab(self, vocab: VocabConfig) -> None:
        self.vocab = vocab
        if self._is_yoloe:
            prompts = self.vocab.all_prompts
            if prompts:
                text_pe = self.model.get_text_pe(prompts)
                self.model.set_classes(prompts, text_pe)

    def infer(self, image_bgr_undistorted: np.ndarray) -> list[Detection2D]:
        h, w = image_bgr_undistorted.shape[:2]
        results = self.model.predict(
            source=image_bgr_undistorted,
            conf=self.conf,
            iou=self.iou,
            imgsz=self.imgsz,
            device=self.device,
            half=self.half,
            verbose=False,
        )
        if not results:
            return []

        res = results[0]
        if res.boxes is None or len(res.boxes) == 0:
            return []

        boxes_xyxy = res.boxes.xyxy.detach().cpu().numpy().astype(np.float32)
        confs = res.boxes.conf.detach().cpu().numpy().astype(np.float32)
        clss = res.boxes.cls.detach().cpu().numpy().astype(np.int32)
        names = res.names

        masks_data = None
        if res.masks is not None and res.masks.data is not None:
            masks_data = res.masks.data.detach().cpu().numpy()

        detections: list[Detection2D] = []
        for idx in range(len(boxes_xyxy)):
            cls_id = int(clss[idx])
            if isinstance(names, dict):
                label = str(names.get(cls_id, str(cls_id)))
            else:
                label = str(names[cls_id])

            bbox = boxes_xyxy[idx]
            if masks_data is not None and idx < masks_data.shape[0]:
                raw_m = masks_data[idx]
                if raw_m.shape[0] != h or raw_m.shape[1] != w:
                    raw_m = cv2.resize(raw_m.astype(np.float32), (w, h), interpolation=cv2.INTER_LINEAR)
                mask = raw_m >= 0.5
            else:
                mask = np.zeros((h, w), dtype=bool)
                x1, y1 = max(0, int(bbox[0])), max(0, int(bbox[1]))
                x2, y2 = min(w, int(bbox[2])), min(h, int(bbox[3]))
                mask[y1:y2, x1:x2] = True

            detections.append(
                Detection2D(
                    label=label,
                    category_group=self.vocab.group_of(label),
                    score=float(confs[idx]),
                    bbox_xyxy=bbox,
                    mask=mask,
                    embedding=None,
                )
            )
        return detections


class OpenClipEmbedder:
    """Open-vocabulary visual crop & text encoder via open_clip (e.g. MobileCLIP-S2 / SigLIP)."""

    def __init__(
        self,
        model_name: str = "MobileCLIP-S2",
        pretrained: str = "datacompdr",
        device: str | None = None,
    ) -> None:
        import open_clip
        import torch

        self.device = device or ("cuda:0" if torch.cuda.is_available() else "cpu")
        self.model, _, self.preprocess = open_clip.create_model_and_transforms(
            model_name, pretrained=pretrained, device=self.device
        )
        self.model.eval()
        self.tokenizer = open_clip.get_tokenizer(model_name)
        self.use_amp = self.device.startswith("cuda")

    def encode_crops(self, crops_bgr: Sequence[np.ndarray], batch_size: int = 16) -> np.ndarray:
        """Encode a list of BGR uint8 crops into (N, D) L2-normalized float32 embeddings."""
        from PIL import Image
        import torch

        if not crops_bgr:
            return np.empty((0, 0), dtype=np.float32)

        embs: list[np.ndarray] = []
        with torch.no_grad():
            for i in range(0, len(crops_bgr), batch_size):
                batch_imgs = []
                for crop in crops_bgr[i : i + batch_size]:
                    rgb = cv2.cvtColor(crop, cv2.COLOR_BGR2RGB)
                    batch_imgs.append(self.preprocess(Image.fromarray(rgb)))
                tensor = torch.stack(batch_imgs, dim=0).to(self.device)
                with torch.amp.autocast("cuda", enabled=self.use_amp):
                    feat = self.model.encode_image(tensor)
                feat = feat.float()
                feat = feat / feat.norm(dim=-1, keepdim=True).clamp(min=1e-8)
                embs.append(feat.cpu().numpy())
        return np.concatenate(embs, axis=0).astype(np.float32)

    def encode_text(self, text: str) -> np.ndarray:
        """Encode a natural language query string into a normalized float32 vector."""
        import torch

        tokens = self.tokenizer([text]).to(self.device)
        with torch.no_grad():
            with torch.amp.autocast("cuda", enabled=self.use_amp):
                feat = self.model.encode_text(tokens)
            feat = feat.float()
            feat = feat / feat.norm(dim=-1, keepdim=True).clamp(min=1e-8)
        return feat[0].cpu().numpy().astype(np.float32)
