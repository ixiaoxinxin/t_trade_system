# 实盘工作台线上部署

## 从 2027 基线启动

`baseline/2027` 是源码基线，不附带个人账本、运行缓存或已训练权重。已有实例升级前先备份自己的交易数据库和账本，再迁移；不要用全新目录替换现有实盘数据。

全新实例安装 `requirements.txt` 后，可以用 `TZ=Asia/Shanghai streamlit run app.py` 启动页面。需要调度时另起 `TZ=Asia/Shanghai python scheduled_refresh.py --daemon`，或使用下面的容器配置。实时报表、样本库和模型由数据刷新与盘后任务逐步生成；没有历史数据时，页面留空不代表程序故障。密钥只放服务环境变量，不提交到 Git。

## 推荐部署方式

当前系统是 Streamlit + Python 服务，线上推荐使用 Render Docker Web Service。

推荐服务名：`t-trade-workbench`

预期访问地址：`https://t-trade-workbench.onrender.com`

部署后容器会同时启动：

- `streamlit run app.py`：提供 iPad 可访问的实盘工作台页面。
- `python scheduled_refresh.py --daemon`：按北京时间自动刷新行情、开盘区间、卖点、午盘验证和收盘复盘。

## 必填环境变量

在 Render 的 Environment 中配置：

- `TZ=Asia/Shanghai`
- `DEEPSEEK_API_KEY`：DS 分析用。
- `PUSHPLUS_TOKEN`：手机推送用。

Render 会读取 `Dockerfile` 和 `render.yaml`，后台刷新守护进程由 Docker 启动，不需要额外打开 `ENABLE_IN_APP_SCHEDULER`。

## 备用部署方式

如果临时使用 Streamlit Community Cloud：

- Main file path 填 `app.py`。
- Python 版本读取 `runtime.txt`。
- 系统依赖读取 `packages.txt`。
- Secrets/环境变量需要配置 `DEEPSEEK_API_KEY`、`PUSHPLUS_TOKEN`、`TZ=Asia/Shanghai`。
- 如果需要页面进程自动拉起后台刷新，额外配置 `ENABLE_IN_APP_SCHEDULER=true`。

## 自动刷新时间

后台按北京时间执行：

- `09:25` 集合竞价开盘区间刷新
- `09:33` 开盘第一轮 T 区间刷新
- `09:39` 开盘计划刷新
- `09:40` 开盘第二轮 T 区间刷新
- `10:00` 早盘确认 T 区间刷新
- `10:50` 午前风控 T 区间刷新
- `13:30` 午后开盘 T 区间刷新
- `14:00` 午后动态刷新
- `14:30` 尾盘前动态刷新
- `15:00` 收盘复盘刷新

## iPad 使用

部署成功后，直接用 iPad Safari 打开 Render 提供的 `https://...onrender.com` 地址。
页面已经加入窄屏适配，表格在移动端横向滚动，按钮保持可点击高度。
