<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/hero-dark.png">
    <img src="docs/hero-light.png" alt="PhoneCam — the control panel for using an Android phone camera as a Linux webcam" width="100%">
  </picture>
</p>

[English](README.md) · **Русский**

Сделано с [Claude Code](https://claude.com/claude-code): ИИ-агент Anthropic для программирования — мой напарник в этом проекте.

# PhoneCam

Камера Android-телефона как вебка в Linux, с нормальным пультом. PhoneCam запускает
`scrcpy --video-source=camera` в устройство `v4l2loopback`, и Discord, OBS, браузеры и всё остальное, что умеет
читать вебку, видят телефон как обычную камеру.

## Что умеет

- выбор телефона (USB или Wi‑Fi) и виртуальной камеры, в которую лить
- объектив, разрешение, FPS, скоростная съёмка 120/240, зум (меньше 1× — ультраширик), фонарик
- поворот, зеркало, битрейт, кодек, буфер против рывков по Wi‑Fi
- окно предпросмотра scrcpy (по желанию)
- изменения на лету: PhoneCam сам перезапускает scrcpy (картинка замирает на ~2 с)
- сам переподключается, если телефон отвалился по Wi‑Fi
- пресеты (звёздочка в заголовке)
- понятные ошибки: если вебку держит другая программа (OBS и т. п.) — скажет, какая
- сам выбирает кодек по тому, что умеет кодировать телефон и декодировать ПК (в `ffmpeg-free` на Fedora есть только
  OpenH264 с потолком H.264 level 5.2, поэтому большие разрешения идут в VP9)

## Что нужно

- `scrcpy` 2.2+ и `adb`, `ffmpeg`
- модуль ядра `v4l2loopback`
- Python 3 с GTK 4 и libadwaita 1.6+ (PyGObject); в Fedora Workstation 41+ уже есть
- телефон на Android 12+ с включённой отладкой по USB или по Wi‑Fi

Загрузить виртуальную камеру (если её нет, PhoneCam сам покажет эту команду):

```
sudo modprobe v4l2loopback devices=1 video_nr=10 card_label="Phone Cam" exclusive_caps=1
```

Чтобы она загружалась при каждом старте, положи `v4l2loopback` в `/etc/modules-load.d/v4l2loopback.conf`, а
`options v4l2loopback devices=1 video_nr=10 card_label="Phone Cam" exclusive_caps=1` — в
`/etc/modprobe.d/v4l2loopback.conf`.

## Установка

```
git clone https://github.com/konzumik/phonecam
cd phonecam
./install.sh
```

Скрипт копирует программу в `~/.local/bin/phonecam` и добавляет **PhoneCam** в меню приложений. Можно и просто
запускать `./phonecam.py` из клона. Настройки, пресеты и кэш камер — в `~/.config/phonecam/`.

## Если что-то не так

- **«Виртуальная камера занята»**: её открыла программа (обычно OBS), пока потока не было. Выключи в ней источник,
  запусти PhoneCam, включи источник обратно.
- **Камеры нет в Discord или браузере**: с `exclusive_caps=1` устройство видно как камера, только пока в него
  пишут, а Discord и Chromium кэшируют список. Сначала запусти PhoneCam, потом перезагрузи приложение (Ctrl+R).
- **Сайт видеочата не принимает камеру**: некоторые отсеивают камеры по имени («Virtual», «OBS», «DroidCam»…).
  Нейтральное `card_label`, например `Phone Cam`, проходит.
- **Телефон не виден по Wi‑Fi**: подключение беспроводной отладки через mDNS нестабильное. Надёжнее
  `adb connect IP:ПОРТ` (IP и порт есть в «Отладке по Wi‑Fi») или кабель.

## Лицензия

MIT © konzumik
