# 제주 관광지 추천 · OpenCLIP

> 이 브랜치(`openclip-model`)는 여행지 추천 모델입니다. 이 모델로 만든 웹서비스 **제주한컷**은 [`main` 브랜치](https://github.com/yangjoon03/OpenClip_Jeju-place-recommendation/tree/main)에 있습니다.

한국어 캡션으로 파인튜닝한 **OpenCLIP(ViT-B/32)** 으로 풍경 **사진** 또는 **문장**을 입력하면
가장 비슷한 **제주 관광지**를 찾아주는 이미지–텍스트 검색 프로젝트입니다.

- **캡션 생성**: Qwen2-VL-7B(4bit) 로 관광지 사진 1장당 한국어 캡션 10개 자동 생성
- **학습**: 이미지–캡션 쌍 contrastive 파인튜닝 (이미지 인코더는 낮은 LR로 망각 방지)
- **추론**: 관광지별 대표 캡션 임베딩 인덱스와 쿼리 임베딩의 코사인 유사도 Top-K
- **웹 데모**: 브라우저에서 바로 검색 (`web/index.html`)

![웹 데모](docs/web-demo.jpg)

---

## 1. 폴더 구조

```
.
├── config.yaml              # 모델 / 데이터 / 학습 / 증강 설정
├── requirements.txt
├── scripts/
│   ├── 00_generate_captions.py   # 이미지 → 한국어 캡션 10종 (Qwen2-VL-7B)
│   ├── 01_prepare_dataset.py     # captions/*.json → train/val 쌍 + 추론 DB
│   ├── 02_train.py               # OpenCLIP contrastive 파인튜닝
│   └── 03_inference.py           # CLI 추천 (이미지 / 텍스트 / 둘 다)
├── web/
│   ├── index.html                # 웹 UI (단독 실행 가능)
│   ├── server.py                 # FastAPI 추천 API + 정적 서빙
│   ├── build_demo_data.py        # spot_index.json → demo_data.js
│   └── demo_data.js              # 데모 모드용 캡션 데이터 (자동 생성)
├── data/<관광지명>/<이미지>      # 관광지 39곳 사진
├── processed/
│   ├── train_pairs.json          # 312쌍 (캡션 0~7)
│   ├── val_pairs.json            #  78쌍 (캡션 8~9)
│   └── spot_index.json           # 관광지 39곳 × 캡션 (추론 DB)
└── checkpoints/history.json      # 학습 loss 기록 (가중치 .pt 는 용량상 제외)
```

> 스크립트는 실행 위치와 상관없이 리포 루트를 기준으로 동작합니다.

---

## 2. 설치

```bash
pip install -r requirements.txt
```

- 학습 / 추론: PyTorch + `open_clip_torch`
- 캡션 생성(00): `transformers`, `bitsandbytes` (4bit 양자화, VRAM 약 10GB)
- 웹 데모: `fastapi`, `uvicorn`

---

## 3. 웹 데모 실행

### 3-1. 그냥 열어보기 (설치 불필요)

`web/index.html` 을 브라우저로 열면 **데모 모드**로 동작합니다.
캡션 2-gram + IDF 기반 키워드 유사도로 추천하며, 데이터셋 갤러리와 UI를 모두 확인할 수 있습니다.

### 3-2. 실제 CLIP 추천

```bash
python web/server.py          # http://127.0.0.1:8000
```

서버가 뜨면 웹 UI가 자동으로 **CLIP 모델 모드**로 전환되어
텍스트 + 이미지 업로드 검색을 모두 지원합니다.
`checkpoints/*.pt` 가 없으면 사전학습 CLIP 가중치로 동작합니다.

| 엔드포인트 | 설명 |
|---|---|
| `GET /api/status` | 모델 상태 / 디바이스 / 체크포인트 |
| `GET /api/spots` | 관광지 목록 |
| `GET /api/image/{idx}` | 관광지 대표 이미지 |
| `POST /api/recommend` | `text`, `image`, `top_k` → Top-K 추천 |

---

## 4. 학습 파이프라인

```bash
# 0) 사진 → 한국어 캡션 10개씩 (captions/*.json)
python scripts/00_generate_captions.py --resume

# 1) 캡션 → 학습 쌍 + 추론 DB (processed/)
python scripts/01_prepare_dataset.py

# 2) OpenCLIP 파인튜닝 (checkpoints/)
python scripts/02_train.py

# 3) CLI 추천
python scripts/03_inference.py --build_index
python scripts/03_inference.py --text "검은 현무암 절벽과 에메랄드빛 바다"
python scripts/03_inference.py --image ./query.jpg --top_k 5
```

### 캡션 10종 (관점 분리)

| id | 관점 | 용도 |
|---|---|---|
| 0 | 전체 풍경 (대표 캡션) | train |
| 1 | 지형 · 지질 | train |
| 2 | 색감 · 빛 | train |
| 3 | 식생 | train |
| 4 | 물 · 바다 · 하늘 | train |
| 5 | 분위기 · 계절 | train |
| 6 | 관광 경험 | train |
| 7 | 공간감 · 규모 | train |
| 8 | 사물 나열 | val |
| 9 | 비유 · 감성 | val |

같은 사진에 서로 다른 관점의 캡션을 붙여 데이터를 늘리고,
캡션 번호로 train/val 을 나눠 동일 사진의 정보 누출을 줄였습니다.

### 주요 설정 (`config.yaml`)

| 항목 | 값 |
|---|---|
| 백본 | ViT-B/32 (`openai` 사전학습) |
| batch size | 8 |
| learning rate | 5e-6 (이미지 인코더 ×0.05) |
| temperature | 0.07 |
| epochs | 50 (early stop patience 20) |
| 증강 | RandomResizedCrop, flip, color jitter 0.4, rotation 15°, random erasing |

---

## 5. 학습 결과

`checkpoints/history.json` 기준 22 에폭 기록:

| | 시작 | 최저 |
|---|---|---|
| train loss | 2.203 | **0.272** (20 ep) |
| val loss | 2.063 | **1.886** (2 ep) |

train loss 는 꾸준히 떨어지지만 val loss 는 2에폭 이후 반등합니다.
관광지 39곳 × 사진 1장이라는 작은 데이터 규모에서 오는 과적합이며,
추론에는 val loss 기준 best 체크포인트(`best_val_model.pt`)를 사용합니다.

**개선 여지**: 관광지당 사진 수 늘리기, 한국어에 더 적합한 텍스트 인코더
(KoCLIP / multilingual CLIP) 사용, 하드 네거티브 샘플링.

---

## 6. 참고

- `checkpoints/*.pt` (각 약 600MB) 는 GitHub 용량 제한으로 포함하지 않았습니다.
  체크포인트 없이도 사전학습 CLIP 가중치로 전체 파이프라인이 동작합니다.
- `data/` 와 `processed/spot_index.json` 의 관광지는 39곳입니다.
  (원본 데이터의 `만장굴` 폴더에는 사진 대신 저장된 웹페이지만 있어 학습·추론에서 제외했습니다.)
- 사진은 학습·연구 목적으로 수집한 제주 관광지 이미지입니다.
