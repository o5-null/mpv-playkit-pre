# mpv-playkit 光纤 S/PDIF 直通配置

## 背景

目标：让 mpv 把 5.1 音频以位流直通方式送到光纤（S/PDIF），由功放解码。

涉及播放包：`dist\stage\mpv-playkit-pre-2026.12.14-7c4a538-windows-x64-vs-aji\`
配置文件：同级 `portable_config\mpv.conf`（portable 模式自动加载）。
备份：`mpv.conf.bak-passthrough-20261221`（改动前原文件）。

前置条件：系统已装 AAF DCH Audio 驱动（11.10.10066.1），光纤端点为
`S/PDIF Out (AAF DCH Audio)`，其 WASAPI 设备 ID：
`wasapi/{5ada7645-2277-467e-9c38-ce09bce95b0a}`。

## 改动内容（mpv.conf 音频段）

```
ao = wasapi
audio-device = "wasapi/{5ada7645-2277-467e-9c38-ce09bce95b0a}"
audio-exclusive = yes
audio-spdif = ac3,dts
#audio-channels = stereo   # 直通时必须注释，强制 stereo 会降混破坏 5.1 位流
```

要点：

- `audio-exclusive=yes`：独占模式绕过 Windows 混音器，把编码音轨原样送到设备。
- `audio-spdif=ac3,dts`：只对 AC-3/DTS **编码音轨**做位流直通。光纤带宽只够
  有损码流，DTS-HD/TrueHD/E-AC3 需 HDMI，不要加入此列表。
- `audio-channels=stereo` 必须注释：否则强制降混，5.1 位流失效。注释后为默认
  `auto-safe`。

## 关键取舍：两种互斥路线

1. **位流直通（本配置）**：音轨本身是编码格式（AC-3/DTS）时，mpv 原样透传，
   不经 AAF DDL、不经 Windows 引擎。音质无损，功放收到原生 AC-3/DTS。
2. **共享模式 + AAF DDL 编码**：音轨是 PCM 多声道（AAC 5.1 / FLAC 5.1）时，
   passthrough 无效，光纤只能出 2ch。此时须换路线：注释掉 `audio-exclusive`
   与 `audio-spdif`，把 `audio-channels` 取消注释并设为 `5.1,stereo`，由 Windows
   混音器把多声道 PCM 交给 AAF DDL 编码成 AC-3 再送光纤。

判断依据：用 `mpv --msg-level=ad=trace` 或播放时看 `track-list` 里音轨的 codec；
AC-3/DTS 走路线 1，其余走路线 2。

## 验证记录（2026-12-21）

用临时 Lua 探针以 `--ao=null --vo=null --idle --config-dir=portable_config` 加载
配置后读属性，确认解析正确、无报错（`--ao=null` 仅用于纯配置验证，不碰真实音频设备）：

```
ao=null                       (探针用 --ao=null 覆盖，配置本身为 wasapi)
audio-device=wasapi/{5ada7645-2277-467e-9c38-ce09bce95b0a}
audio-exclusive=yes
audio-spdif=ac3,dts
audio-channels=auto-safe
```

## 最终方案（2026-12-21）：lavcac3enc 实时转码（当前生效配置）

用户真实片源 `DDP5.1` 的音轨是 **E-AC-3（ATSC A/52B）**，5.1ch / 48kHz / 640kbps。
纯位流直通对它无效，实测根因三点：

1. `audio-spdif=ac3,dts,eac3` 时 mpv 选 `spdif_eac3` 直通解码器，但 E-AC-3 的 IEC958
   封装固定 **192kHz**，AAF 端点 `Trying spdif-eac3 @ 192000hz -> unsupported`，
   `spdif-ac3 @ 192000hz` 也不支持 → 回退软件解码 → OSD 显示 `6→2 / floatp→s32`。
2. 共享模式 + `audio-channels=5.1` 时，端点 `Trying 5.1 float @ 48000hz -> close`，
   只接受 `stereo float` → AAF DDL 编码未暴露给应用，5.1 PCM 也进不去。
3. 纯 AC-3 测试音能直通，是因为 AC-3 封装为 48kHz，端点接受 `spdif-ac3 @ 48000hz`。

**最终配置**：不用 audio-spdif，改用 ffmpeg 的 `lavcac3enc` 滤镜把任意音轨解码后实时
编码成 AC-3、`tospdif=yes` 输出 S/PDIF 格式（自动重采样到 48kHz），配合独占模式：

```
ao = wasapi
audio-device = "wasapi/{5ada7645-2277-467e-9c38-ce09bce95b0a}"
audio-exclusive = yes
af = lavcac3enc=tospdif=yes:bitrate=640
#audio-channels = stereo   # 保持注释
```

真实片源验证（正式配置、无命令行覆盖）：
```
[ao/wasapi] Trying stereo spdif-ac3 @ 48000hz (exclusive) -> ok
AO: [wasapi] 48000Hz stereo 2ch spdif-ac3
in_ch=6  ao_fmt=spdif-ac3
```
`stereo 2ch` 是 IEC958 位流封装，非降混；内部为 AC-3 5.1（640kbps）。功放应点亮
Dolby Digital 5.1 指示灯。这样 E-AC-3 / DTS / PCM 多声道统一转成 AC-3 走光纤，
代价是 AC-3→AC-3 的二次有损编码（对纯 AC-3 片源），换来获取 5.1 的通用性。

## 关键排错：OSD 显示 `6→2 / floatp→s32` 的真相（2026-12-21）

配置改完后用户播放，OSD 仍显示 `Channels: 6→2`、`Format: floatp→s32`，一度误判为
passthrough 失败。实际用详细日志复测证明**配置是正确的**：

```
[ad] Selected decoder: spdif_ac3 - libavformat/spdifenc audio pass-through decoder
[ao/wasapi] Trying stereo spdif-ac3 (16/16 bits) @ 48000hz (exclusive) -> ok
AO: [wasapi] 48000Hz stereo 2ch spdif-ac3
```

- `spdif-ac3` 格式被 WASAPI 接受，音轨走 `spdif_ac3` 直通解码器，未经软件解码。
- `AO: ... stereo 2ch spdif-ac3` 里的 `stereo 2ch` 是 IEC958 位流的物理封装（AC-3
  位流装进 2ch 容器），**不是降混**；里面承载的仍是 6ch AC-3 位流。
- 用户 OSD 的 `6→2 / floatp→s32` 来自**改配置前就打开的旧 mpv 进程**：mpv 只在启动时
  读配置，改完 mpv.conf 必须完全退出旧窗口再重开，新配置才生效。

**结论：改完 mpv.conf 后必须重启 mpv 实例。** 验证时若看到 `spdif-ac3` / `spdif-dts`
字样即为直通成功，看到 `floatp/pcm` 字样说明跑的还是旧配置或音轨非编码格式。

## 验证方法（可复现）

用 ffmpeg 生成 5.1 AC-3 测试音，mpv 详细日志播放：
```
ffmpeg -f lavfi -i "sine=frequency=440:sample_rate=48000:duration=30" ... (6 路) \
  -filter_complex "join=inputs=6:channel_layout=5.1" -c:a ac3 -b:a 640k test51.ac3
mpv --msg-level=ao=trace,ad=trace test51.ac3   # 看 AO 是否 spdif-ac3
```

注：本包 `save_global_props` 脚本会让 `--length=1` 短播放卡住不退出，验证时用较长
时长或探针脚本主动 `quit`，结束时只结束本次调试 PID，勿全局 kill mpv。
