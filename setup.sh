#!/bin/bash
# ==== A股分析环境安装脚本 ====
# 使用方法：在终端中执行 bash setup.sh

echo "======================================="
echo "  A股股票分析 - 环境安装"
echo "======================================="
echo ""

# 检查 Python
echo "1. 检查 Python..."
python3 --version
if [ $? -ne 0 ]; then
    echo "错误：未找到 Python3，请先安装 Python3"
    exit 1
fi
echo "   Python 环境正常"
echo ""

# 升级 pip
echo "2. 升级 pip..."
python3 -m pip install --upgrade pip --quiet
echo "   pip 升级完成"
echo ""

# 安装依赖包
echo "3. 安装依赖包（可能需要几分钟）..."
python3 -m pip install -r requirements.txt --quiet
echo "   依赖包安装完成"
echo ""

echo "======================================="
echo "  安装完成！"
echo ""
echo "  启动方式：在终端执行以下命令"
echo "  streamlit run stock_app.py --server.headless true --server.port 8501"
echo ""
echo "  然后在浏览器中打开 http://localhost:8501"
echo "======================================="
