# 第三方组件与开源许可说明（Third-Party Notices）

**歌紡ぎ · Utatsumugi** 的便携发布包内嵌了以下开源运行环境、依赖库、字体与预训练模型。各组件保留其各自的版权归属与开源许可协议。

## 运行环境与核心框架

- **Python 3.13** — Python Software Foundation License v2 (PSF-2.0)  
  https://www.python.org/
- **PySide6 / Qt for Python** — GNU Lesser General Public License v3.0 (LGPLv3)  
  https://wiki.qt.io/Qt_for_Python
- **FFmpeg 9.0.2 (gyan.dev Essentials Build)** — GNU General Public License v3.0 (GPLv3, compiled with `--enable-gpl --enable-version3`)  
  源码与构建信息见 https://ffmpeg.org/ 与 https://www.gyan.dev/ffmpeg/builds/
- **ONNX Runtime / DirectML** — MIT License  
  https://github.com/microsoft/onnxruntime
- **Python 第三方依赖**（`NumPy`、`SciPy`、`Pillow`、`Janome`、`pykakasi`、`jaconv`、`fontTools`、`imageio-ffmpeg` 等）  
  各自许可文本及元数据保留于便携包 `app/vendor/`、`app/audio_vendor/`、`app/ui_vendor/` 与 `app/gpu_vendor/` 对应包的 `.dist-info` 目录中。

## 内置模型与字体

- **UVR MDX-Net 伴奏 / 和声 / 去混响模型**（`UVR-MDX-NET-Inst_HQ_3.onnx`、`UVR_MDXNET_KARA_2.onnx`、`Reverb_HQ_By_FoxJoy.onnx`）— MIT License  
  来源：https://github.com/TRvlvr/model_repo/releases/tag/all_public_uvr_models
- **kaiwa-kana-ctc**（`model.int8.onnx`、`vocab.json`）— Apache License 2.0（基座模型 `reazon-research/japanese-wav2vec2-large` 为 Apache-2.0，训练数据 Common Voice 为 CC0；完整说明见 `models/README.md` 与 `models/Apache-2.0.txt`）  
  来源：https://huggingface.co/shrippen/kaiwa-kana-ctc
- **CLIP ViT-B/32 ONNX**（`models/mad/vision.onnx`、`text.onnx`、`tokenizer.json`）— MIT License  
  来源：https://huggingface.co/Xenova/clip-vit-base-patch32
- **DeepGHS Anime Face Detection**（`models/mad/face.onnx`）  
  来源：https://huggingface.co/deepghs/anime_face_detection
- **RapidOCR 文本检测模型**（`models/mad/text_detect.onnx`）— Apache License 2.0  
  来源：https://pypi.org/project/rapidocr-onnxruntime/
- **NINJAL 変体仮名フォント Ver.1.01**（`ui_assets/ninjal_hentaigana/ninjal_hentaigana.ttf`）— Apache License 2.0（完整许可与上游说明见 `ui_assets/ninjal_hentaigana/LICENSE.txt` 与 `UPSTREAM.md`）  
  来源：https://cid.ninjal.ac.jp/kana/font/

## 外部软件与在线检索致谢

Adobe Premiere Pro、After Effects、Audition、DaVinci Resolve、NicoKara Maker 3、Strange Uta Game (SUG)、Lin-K Lyrics、RhythmicaLyrics 等第三方应用**不随本软件或便携包分发**，需由用户另行安装并遵守各自许可协议。

联网查词与人名核对功能（仅在用户主动触发时发起请求）调用公开接口：LRCLIB（https://lrclib.net/）、日语维基百科、Bangumi 番组计划、萌娘百科与百度百科。
