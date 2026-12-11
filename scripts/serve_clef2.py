"""Cloudflare Clef-2 from its open weights on Modal, behind a System One endpoint for the `laya` provider; see docs/running.md."""
import time

import modal
from systemone_gate import refusal, require_key

REPO, REVISION = "Cloudflare/clef-2", "0fe0dd34811ce7402715d7f37ea48ae3147394df"
APP = "decision-bench-clef-2"
MAX_LEN = 16384

app = modal.App(APP)
cache = modal.Volume.from_name(f"{APP}-cache", create_if_missing=True)
image = (
    modal.Image.debian_slim(python_version="3.12")
    .uv_pip_install("torch==2.14.0", "torchvision==0.29.0", index_url="https://download.pytorch.org/whl/cu130")
    .uv_pip_install("transformers==5.26.0", "huggingface-hub==2.6.0", "tokenizers==0.23.3", "safetensors==0.8.0",
                    "tiktoken==0.14.0", "accelerate==1.16.0", "xgrammar==0.2.9", "pillow==12.3.0", "fastapi==0.116.1")
    .env({"HF_HOME": "/hf", "HF_HUB_DISABLE_PROGRESS_BARS": "1", "TOKENIZERS_PARALLELISM": "false",
          "PYTHONUNBUFFERED": "1"})
    .add_local_python_source("systemone_gate")
)
KEY = require_key("CLEF2_API_KEY")
secret = modal.Secret.from_dict({"CLEF2_API_KEY": KEY})


def snapshot():
    from huggingface_hub import snapshot_download
    return snapshot_download(REPO, revision=REVISION)


def decode_images(urls):
    """PIL images from the adapter's `data:image/...;base64,` URIs; ValueError for anything else."""
    import base64
    import io

    from PIL import Image
    images = []
    for url in urls:
        header, _, data = str(url).partition(",")
        if not (header.startswith("data:image/") and header.endswith(";base64")):
            raise ValueError("images must be base64 data:image URIs")
        images.append(Image.open(io.BytesIO(base64.b64decode(data, validate=True))).convert("RGB"))
    return images


@app.function(image=image, volumes={"/hf": cache}, secrets=[secret], cpu=8, memory=16384, timeout=7200)
def download():
    print(snapshot())
    cache.commit()


# ponytail: one H100 holds the backbone only because the n-gram table stays in CPU RAM; move to H200 if it OOMs.
@app.cls(image=image, gpu="H100", cpu=8, memory=(98304, 196608), volumes={"/hf": cache}, secrets=[secret],
         max_containers=1, scaledown_window=300, startup_timeout=1800, timeout=600)
class Clef2:
    @modal.enter()
    def load(self):
        import sys

        import torch
        started = time.time()
        path = snapshot()
        sys.path.insert(0, path)
        import joint_schema_model
        self.jsm = joint_schema_model
        self.model, self.processor = joint_schema_model.load_release_model(path, device="cuda",
                                                                           offload_ngram_to_cpu=True)
        cache.commit()
        print(f"serving {REPO}@{REVISION[:12]} on {torch.cuda.get_device_name(0)}, torch {torch.__version__}, "
              f"ready in {time.time() - started:.0f}s")

    def answer(self, body):
        """The card's systemone() answer; ValueError for bad input, OverflowError above MAX_LEN instead of truncating."""
        request = {**body, "images": decode_images(body.get("images") or [])}
        probe = self.jsm.encode_record(self.processor.tokenizer, request, max_length=MAX_LEN + 1,
                                       processor=self.processor)
        if len(probe.input_ids) > MAX_LEN:
            raise OverflowError(f"input exceeds {MAX_LEN} tokens")
        return self.jsm.systemone(self.model, self.processor, request, max_length=MAX_LEN)

    @modal.asgi_app(label="clef-2-api")
    def web(self):
        from fastapi import FastAPI, Header, HTTPException
        api = FastAPI()

        @api.post("/v1/systemone")
        def systemone(body: dict, authorization: str = Header("")):
            if refused := refusal(authorization, body, KEY, REPO):
                raise HTTPException(*refused)
            try:
                return self.answer(body)
            except OverflowError as e:
                raise HTTPException(400, str(e)) from e
            except ValueError as e:
                raise HTTPException(422, str(e)) from e

        return api
