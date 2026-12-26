# Local LLM Monitor

Windows에서 CPU와 코어별 부하, RAM, 디스크 읽기·쓰기 속도를 1초 간격으로 확인하는 한국어 대시보드입니다. NVIDIA NVML을 사용할 수 있으면 첫 번째 GPU의 사용률, 온도, 전력과 VRAM도 표시합니다.

![Qwen4 E75-64K가 응답을 생성하는 동안의 코어별 부하, 생성 속도, 컨텍스트 및 누적 사용률](docs/dashboard.png)

대시보드 서버는 창을 최소화해도 최근 60초의 측정값을 메모리에 보관합니다. 화면으로 돌아오면 CPU·GPU 부하, GPU 온도, 디스크 읽기·쓰기 그래프가 복원됩니다. 추론 서버가 가동 중일 때의 누적 사용률은 별도로 SQLite에 저장됩니다.

## 실행

Windows와 Python 3.10 이상이 필요합니다. 저장소 루트에서 PowerShell로 실행합니다.

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe monitor\dashboard.py
```

브라우저에서 [대시보드](http://127.0.0.1:19437)를 엽니다. 자동으로 브라우저를 열지 않으려면 실행 명령 끝에 `--serve`를 붙입니다. 종료하려면 터미널에서 Ctrl+C를 누릅니다.

## 추론 서버 연동 범위

기본 실행 시 시스템 지표를 볼 수 있습니다. 추론 속도, 컨텍스트, 요청 취소, 추론 모드 적용과 사용 이력은 별도 Agent75 환경의 llama.cpp 서버를 전제로 합니다. 일반 Ollama 서버를 자동으로 감지하지 않습니다.

기존 환경에서는 `monitor` 폴더와 같은 위치의 `agent75/service.json`, `owner.json`, `logs/live-<profile>.log`를 읽습니다. E75와 F75 계열 프로필을 지원합니다. 메트릭과 취소 요청에는 로컬 포트 19436과 `%LOCALAPPDATA%\LLMBench\agent75.key`가 필요합니다. 서버와 인증 키, 실행 기록은 배포본에 포함하지 않습니다.

사용량 통계와 추론 모드 설정은 `%LOCALAPPDATA%\LLMBench`에 저장합니다. 같은 계정의 기존 설치와 저장 위치를 공유합니다. 사용량 집계와 CSV 내보내기 테스트는 `python monitor\test_usage.py`로 실행합니다.
