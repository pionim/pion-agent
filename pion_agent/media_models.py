import asyncio
import base64
import os
import re
import tempfile
from collections.abc import Awaitable, Callable
from datetime import date
from pathlib import Path
from threading import Lock
from typing import TYPE_CHECKING, Literal
from uuid import uuid4

from pion_agent.config import Config, ResolvedModel, resolve_model
from pion_agent.errors import UserFacingError
from pion_agent.paths import Home, _mkdir_private

if TYPE_CHECKING:
    from openai import AsyncOpenAI

Purpose = Literal["image", "transcription", "speech"]
# models.transcription 的服务商写成这个名字时，用内置的本地转写。
LOCAL_TRANSCRIPTION_PROVIDER = "local-whisper"
_OUTBOX_LOCK = Lock()
_LOCAL_MODELS: dict[tuple[str, str], object] = {}
_LOCAL_LOCK = Lock()
LOCAL_INSTALL_HINT = "本地转写需要 faster-whisper，请在主机运行 pip install 'pion-agent[voice]'"


class MediaError(UserFacingError):
    pass


def media_model(config: Config, secrets: dict[str, str], purpose: Purpose) -> ResolvedModel | None:
    ref = {
        "image": config.image_model,
        "transcription": config.transcription_model,
        "speech": config.speech_model,
    }[purpose]
    if ref is None:
        return None
    try:
        return resolve_model(config, secrets, ref)
    except UserFacingError:
        return None


def _client(model: ResolvedModel, timeout: float) -> "AsyncOpenAI":
    from openai import AsyncOpenAI

    return AsyncOpenAI(
        base_url=model.provider.base_url, api_key=model.api_key, timeout=timeout, max_retries=0,
    )


def _image_suffix(data: bytes) -> str:
    if data.startswith(b"\xff\xd8\xff"):
        return ".jpg"
    if data.startswith(b"RIFF") and data[8:12] == b"WEBP":
        return ".webp"
    return ".png"


async def generate_image(model: ResolvedModel, prompt: str, *, size: str, timeout: float,
                         fetch: Callable[[str], Awaitable[bytes]]) -> tuple[bytes, str]:
    from openai import APITimeoutError

    try:
        async with asyncio.timeout(timeout), _client(model, timeout) as client:
            response = await client.images.generate(model=model.model, prompt=prompt, size=size)
            if response.data:
                image = response.data[0]
                if image.b64_json:
                    data = base64.b64decode(image.b64_json, validate=True)
                elif image.url:
                    data = await fetch(image.url)
                else:
                    data = b""
                if data:
                    return data, _image_suffix(data)
    except (TimeoutError, APITimeoutError):
        raise MediaError("图像生成超时") from None
    # SDK 错误和下载回调的异常都可能包含未经清理的服务端内容。
    except Exception:  # noqa: BLE001
        raise MediaError("图像生成失败，请检查图像服务配置或稍后重试") from None
    raise MediaError("图像服务未返回图像")


def _audio_filename(path: Path, header: bytes) -> str:
    if path.suffix:
        return path.name
    if header.startswith(b"OggS"):
        return f"{path.name}.ogg"
    if header.startswith(b"RIFF") and header[8:12] == b"WAVE":
        return f"{path.name}.wav"
    if header.startswith(b"ID3"):
        return f"{path.name}.mp3"
    return path.name


async def transcribe(model: ResolvedModel, path: Path, *, language: str | None, timeout: float) -> str:
    from openai import APITimeoutError

    try:
        async with asyncio.timeout(timeout), _client(model, timeout) as client:
            with path.open("rb") as audio:
                filename = _audio_filename(path, audio.read(12))
                audio.seek(0)
                options = {} if language is None else {"language": language}
                response = await client.audio.transcriptions.create(
                    model=model.model, file=(filename, audio), **options,
                )
            if isinstance(response.text, str):
                return response.text
    except (TimeoutError, APITimeoutError):
        raise MediaError("语音转写超时") from None
    except Exception:  # noqa: BLE001 - 不把 SDK 异常或本地路径暴露给调用方。
        raise MediaError("语音转写失败，请检查音频文件和转写服务配置") from None
    raise MediaError("转写服务未返回文字")


async def synthesize(model: ResolvedModel, text: str, *, voice: str, fmt: str, timeout: float) -> bytes:
    from openai import APITimeoutError

    try:
        async with (
            asyncio.timeout(timeout),
            _client(model, timeout) as client,
            client.audio.speech.with_streaming_response.create(
                model=model.model, input=text, voice=voice, response_format=fmt,
            ) as response,
        ):
            return await response.read()
    except (TimeoutError, APITimeoutError):
        raise MediaError("语音合成超时") from None
    except Exception:  # noqa: BLE001 - 不暴露未经清理的 SDK 异常。
        raise MediaError("语音合成失败，请检查语音服务配置或稍后重试") from None


def save_outbox(home: Home, data: bytes, suffix: str) -> Path:
    if re.fullmatch(r"\.[a-zA-Z0-9]+", suffix) is None:
        raise MediaError("媒体文件扩展名无效")
    directory = home.outbox_dir / date.today().isoformat()
    temporary = None
    try:
        _mkdir_private(directory)
        with tempfile.NamedTemporaryFile(dir=directory, delete=False) as file:
            temporary = Path(file.name)
            os.fchmod(file.fileno(), 0o600)
            file.write(data)
        with _OUTBOX_LOCK:
            path = directory / f"{uuid4().hex[:8]}{suffix}"
            while os.path.lexists(path):
                path = directory / f"{uuid4().hex[:8]}{suffix}"
            temporary.replace(path)
        return path
    except OSError:
        raise MediaError("无法保存媒体文件，请检查发送目录权限和磁盘空间") from None
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


class Transcriber:
    """把一条音频转成文字。API 和本地两种后端共用这个接口。"""

    label: str

    async def transcribe(self, path: Path, *, language: str | None, timeout: float) -> str:
        raise NotImplementedError


class _ApiTranscriber(Transcriber):
    def __init__(self, model: ResolvedModel):
        self._model = model
        self.label = f"{model.provider.name}/{model.model}"

    async def transcribe(self, path: Path, *, language: str | None, timeout: float) -> str:
        return await transcribe(self._model, path, language=language, timeout=timeout)


def local_whisper_installed() -> bool:
    try:
        import faster_whisper  # noqa: F401
    except ImportError:
        return False
    return True


def local_whisper_dir(home: Home) -> Path:
    return home.root / "models" / "whisper"


def load_local_whisper(home: Home, size: str):
    """在本进程里加载一次模型；首次使用会下载到 profile 的 models/whisper 目录。"""
    root = str(local_whisper_dir(home))
    with _LOCAL_LOCK:
        model = _LOCAL_MODELS.get((size, root))
        if model is None:
            try:
                from faster_whisper import WhisperModel
            except ImportError:
                raise MediaError(LOCAL_INSTALL_HINT) from None
            try:
                model = WhisperModel(size, device="cpu", compute_type="int8", download_root=root)
            except Exception:  # noqa: BLE001 - 不把下载或加载的内部异常交给调用方。
                raise MediaError(f"本地转写模型 {size} 加载失败，请检查模型名和网络") from None
            _LOCAL_MODELS[(size, root)] = model
        return model


class _LocalTranscriber(Transcriber):
    def __init__(self, home: Home, size: str):
        self._home = home
        self._size = size
        self.label = f"{LOCAL_TRANSCRIPTION_PROVIDER}/{size}"

    def _run(self, path: Path, language: str | None) -> str:
        model = load_local_whisper(self._home, self._size)
        with _LOCAL_LOCK:
            try:
                segments, _ = model.transcribe(str(path), language=language, vad_filter=True)
                return "".join(segment.text for segment in segments)
            except Exception:  # noqa: BLE001
                raise MediaError("语音转写失败，请检查音频文件") from None

    async def transcribe(self, path: Path, *, language: str | None, timeout: float) -> str:
        try:
            async with asyncio.timeout(timeout):
                return await asyncio.to_thread(self._run, path, language)
        except TimeoutError:
            raise MediaError("语音转写超时") from None


def transcriber(config: Config, secrets: dict[str, str], home: Home) -> Transcriber | None:
    ref = config.transcription_model
    if ref is not None and ref.provider == LOCAL_TRANSCRIPTION_PROVIDER:
        return _LocalTranscriber(home, ref.model)
    model = media_model(config, secrets, "transcription")
    return None if model is None else _ApiTranscriber(model)

