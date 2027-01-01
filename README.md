# 机械革命电池养护 · 充电上限

> 给机械革命 / 同方（Uniwill）笔记本用的 **EC 硬件级充电上限工具**：设置 80% 后由 EC 门控停止充电，现代高 DPI 界面，并附带一个极轻量的登录守护进程，确保重启后限充仍然生效。

**当前版本：v1.5**（2027-01-01）　[下载 Release](https://github.com/Super12318/Mechrevo-Battery-Care/releases/tag/v1.5)　[查看改版说明](CHANGELOG.md)

![界面截图](screenshot.png)

## 这是什么

- 一个 Windows 小工具，用滑块把电池充电上限设成 **50%–100%**（推荐 80%）。
- 通过机械革命控制中心提供的 `\\.\ACPIDriver` 免管理员通道读写 EC 寄存器，不打包、不转发任何 OEM 驱动。
- 不是驱动，不做烤机，不修改 BIOS，不修改 `0x0770` ROM ID。
- 数据只在本机处理，不联网、无广告。

## 功能

- 现在电量 → 目标上限 → 供电方式的流程卡片
- 当前电量、充电状态、硬件上限、门控状态、平台码、ROM ID 一屏展示
- 50 / 60 / 70 / 80 / 90 / 100% 六档滑块
- 「写入并持久化」：写入实时上限并打开 EC 门控
- 「恢复充满」：清除上限并把门控交还给控制中心
- 后台线程执行，界面不卡死
- 高 DPI CustomTkinter 界面
- 登录守护进程：重启后自动重新接管门控，约 1 秒生效

## 运行环境

- Windows 10 / 11 x64
- 机械革命 / 同方（Uniwill）EC 笔记本，且已安装机械革命控制中心（提供 `UWACPIDriver.sys` / `\\.\ACPIDriver`）
- Python 3.10+（带 tkinter）
- `customtkinter`（见 `requirements.txt`）
- 不需要管理员权限

> 机械革命内部平台不统一：星耀 14、无界 14 Pro 等其它 EC 体系可能不适用。第一次使用前请先运行上游的只读探测脚本确认通道，见 [兼容性说明](https://github.com/Leo-stro/mechrevo-charge-limit#找不到-ec先分清你属于哪一类)。

## 安装与运行

```powershell
pip install -r requirements.txt
python battery_charge.pyw
```

也可以把 `battery_charge.pyw` 的打开方式设为 `pythonw.exe`，双击运行。

### 让重启后自动生效

不同机型对限充的保持方式不同：

- 部分 Uniwill 机型会把实时上限写进掉电保持区 `0x087F`，重启后由固件自己维持；
- 另一些机型（例如测试的 JIGUANG / RPL_HX，BIOS N.1.21MRO16）不会保存，恢复原厂门控码 `0x07C3=0x07` 后约 1 秒内限值就会被清零。这类机型必须让门控保持 `0x04`。

`battery_keepalive.pyw` 就是为此准备的轻量守护进程（Python 标准库，无 GUI、无轮询刷屏）：

```powershell
# 在仓库目录运行一次，创建当前用户的“启动”文件夹快捷方式
powershell -NoProfile -ExecutionPolicy Bypass -File .\install_startup.ps1
```

脚本会在 `%APPDATA%\Microsoft\Windows\Start Menu\Programs\Startup\` 创建快捷方式；下次登录后自动开始守护。守护进程约每秒检查一次，把门控保持为 `0x04`、实时上限保持为目标值。删除该快捷方式并重启即可退出守护，之后由控制中心接管。

界面写入档位时会同时写 `target_limit.txt`，守护进程会跟随这个文件中的目标值；点「恢复充满」时写入 0，守护会自动清理门控并还原原厂平台码。

## 工作原理

机械革命 EC 的充电限值相关寄存器：

| 地址 | 含义 | 说明 |
|---|---|---|
| `0x07B9` | 实时上限 bits[6:0] | 可写，bit7 表示已到达上限 |
| `0x07C3` | 平台门控码 | 值等于 `0x04` / `0x05` 时门控成立 |
| `0x0742` bit2 | 限充控制环路激活 | 读取它判断是否生效 |
| `0x087F` | 固件存储上限 | 主机不可直接读写；只有固件愿意保存时才持久 |

写入流程：

1. 写 `0x07B9 = 目标百分比`
2. 写 `0x07C3 = 0x04` 打开门控
3. 等待约 7 秒，核对 `0x0742` bit2 与实时上限
4. 需要持久化的机型，由守护进程持续保持 `0x07C3 = 0x04`

> **踩坑记录**：在本仓库测试的 JIGUANG / RPL_HX 上，把 `0x07C3` 临时设为 `0x04` 再恢复原厂 `0x07` 后，`0x07B9` 会在一秒内被清零、门控关闭——固件没有把值写进 `0x087F`。因此该机型不能只依赖“临时开门控”的固件存储技巧，需要 `battery_keepalive.pyw` 的登录守护。上游 README 的固件存储方法主要在 WUJIE15X 等机型实测通过。

## 使用提示

- 电池当前高于上限时不会立刻掉到上限；等它自然降到新上限附近后，插电应停在目标值。
- 建议先用 80%（官方平衡档）；更激进养护可选 60% 或 70%。
- 如果写入后门控没有置位，程序会给出提示，可重试一次。
- 电池彻底耗尽时 EC 可能丢失存储值，登录守护会在下次启动后重新接管。

## 文件说明

| 文件 | 作用 |
|---|---|
| `battery_charge.pyw` | 主界面（CustomTkinter） |
| `battery_keepalive.pyw` | 登录守护：保持 EC 门控与目标上限 |
| `install_startup.ps1` | 创建当前用户的登录启动快捷方式 |
| `screenshot.png` | 界面截图 |
| `requirements.txt` | Python 依赖 |
| `CHANGELOG.md` | 版本更新记录与改版说明 |
| `LICENSE` | MIT 许可证 |

## 上游与许可

EC 寄存器协议、只读探测与固件存储思路来自 [Leo-stro/mechrevo-charge-limit](https://github.com/Leo-stro/mechrevo-charge-limit)（MIT）。本项目在其基础上重做了高 DPI 界面，并针对不保存 `0x087F` 的机型加入了登录守护和 `target_limit.txt` 联动。

MIT License，详见 [LICENSE](LICENSE)。
