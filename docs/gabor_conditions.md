# Gabor Condition1 · Condition2 실험

`GABOR_PYTHON.py`에서 조건별 세션을 선택합니다. 기본 설정은 조건마다 50 trial, 모든 trial 보상, 검은 배경입니다. 현재 저장소의 Arduino 펌웨어와 `CONFIG`, `TRIGGERS`, `CUE_ON/OFF` 명령으로 동작합니다.

| 조건 | 보상 3~2초 전 | 보상 2~1초 전 | 보상 1초 전~보상 | 보상 시점 |
|---|---|---|---|---|
| Condition1 | 검은 배경 | 최대 대비 Gabor | 검은 배경 | 물 제공 |
| Condition2 | 대비 0→최대값 선형 증가 | 최대 대비 Gabor 유지 | 검은 배경 | 물 제공 |

보상은 `TRIAL_START` 후 6초에 예정됩니다. Condition1은 4~5초, Condition2는 3~5초에 표시됩니다. Pi는 실제 화면 갱신 완료 시점부터 표시 지속시간을 재므로 USB 통신과 화면 주사율에 따른 지연이 있습니다. `DISPLAY_ON/OFF`, `CUE_ON/OFF`, `REWARD_ON` 기록으로 실제 소프트웨어 타이밍을 확인할 수 있습니다. 광출력 타이밍의 검증에는 모니터 측정이 필요합니다.

이전 Gabor 설정을 사용합니다. 지름 276px, 6 cycles, 방향 45°, 위상 0°, 최대 대비 설정 1.0, `sigma_fraction=0.29578217`이며 화면 중앙에 표시됩니다. 이 생성식에서 위상 0°는 중앙의 밝은 줄무늬가 최대 밝기에 오도록 합니다. 검은 배경에서 대비 설정은 밝은 줄무늬의 픽셀 밝기를 조절합니다. Condition2는 60Hz를 목표로 약 1초 동안 밝기를 증가시키고, 최대값에 도달한 뒤 약 1초 유지합니다. 최대값의 픽셀 패턴은 Condition1과 같습니다. 모니터의 실제 휘도 변화는 감마 보정과 측정에 따라 달라집니다.

## Pi에서 실행

```bash
cd ~/visual_cue_ex
git pull --ff-only origin main
DISPLAY=:0 python3 GABOR_PYTHON.py --condition 1 --port /dev/ttyACM0 --mouse-id B67 \
  --task operant --iti-distribution exponential --iti-min-s 30 --iti-max-s 40 \
  --iti-exponential-scale-s 3 --exit-when-done
```

Condition2는 위 명령의 `--condition 1`을 `--condition 2`로 바꿉니다. 준비 후 SSH 터미널에 `start`를 입력하고 Enter를 누릅니다. `--task pavlovian`을 선택하면 보상 후 4초에 trial을 끝내고 다음 ITI를 시작합니다. `--task operant`는 보상 후 첫 lick과 밸브 닫힘을 확인한 뒤 다음 ITI를 시작합니다. 밸브 개방은 30ms입니다.

ITI는 `--iti-distribution uniform` 또는 `exponential`로 선택합니다. 기본값은 30–40초의 정수 단위 절단 지수분포, 시간 상수 3초입니다. 첫 trial 전 대기는 90초이며 세션 시작 표시 약 3초 뒤부터 계산됩니다. 설정 파일은 `config/gabor_conditions.json`입니다.

시행표를 자동 생성할 때는 실행마다 새 순서를 만듭니다. 같은 ITI 순서를 여러 세션에 적용하려면 다음처럼 50행 시행표를 만듭니다.

```bash
python3 generate_schedule.py --config config/gabor_conditions.json --seed 123 \
  --iti-distribution exponential --iti-min-s 30 --iti-max-s 40 \
  --out schedules/gabor50_seed123.csv
DISPLAY=:0 python3 GABOR_PYTHON.py --condition 2 --port /dev/ttyACM0 --mouse-id B67 \
  --schedule schedules/gabor50_seed123.csv --iti-min-s 30 --iti-max-s 40 --exit-when-done
```

시행표 열은 `Trial,ITI_Duration_S,Rewarded`이며, 50개 trial 모두 `Rewarded=1`입니다. 분포는 시행표 생성 시 선택합니다.

## 화면 모의 시험

```bash
python3 GABOR_PYTHON.py --condition 2 --simulate --demo --windowed --autostart --exit-when-done
```

이 명령은 가상 보드에서 3 trial을 실행합니다. 실제 세션 기본 trial 수는 50입니다.

## 기록

세션마다 `data/` 아래 고유 폴더에 `events.csv`, `schedule.csv`, `metadata.json`을 저장합니다. `metadata.json`의 `gabor_condition`, `gabor_contrast`와 `config.session`에 조건, 대비 변화, ITI와 타이밍을 기록합니다. 이벤트의 `CONDITION1_ON` 또는 `CONDITION2_ON` 값은 trial 번호이고, `CUE_CONTRAST` 값은 표시한 대비 설정값입니다.

D7은 각 조건의 예정 cue 시작과 reward 100ms 전에 20ms 펄스를 보냅니다. 시간 정렬에는 `CUE_TRIGGER_ON`과 `REWARD_TRIGGER_ON`을 사용합니다. Cue 표시 시작은 Condition2의 대비 0인 첫 화면 갱신을 기준으로 기록됩니다. 이후 첫 밝은 화면은 다음 갱신부터 표시됩니다.
