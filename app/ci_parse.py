"""CI 辅助脚本：从 output.txt 解析 alert level 和 score"""
import sys, re

with open("output.txt", "r", encoding="utf-8", errors="replace") as f:
    text = f.read()

# 解析 alert: 先查硬错误 [ERROR]/Traceback，非致命 [WARN] 只在无正常信号时降级。
# 硬错误必须优先，不能被此前已打印的 [YELLOW] 等覆盖；缺少输出为 unknown。
if re.search(r'\[ERROR\]|Traceback', text):
    alert = "error"
elif (m := re.search(r'\[(SILENT|YELLOW|RED)\]', text)):
    alert = m.group(1).lower()
elif re.search(r'\[WARN\]', text):
    alert = "error"
else:
    alert = "unknown"

# 解析 score（兼容 Score: 2.0/9.5、Score: 2、Score=2.0）
m = re.search(r'Score[:=]\s*(\d+(?:\.\d+)?)', text)
score = m.group(1) if m else "0"

# 输出给 GitHub Actions
with open("alert_result.txt", "w") as f:
    f.write(f"alert={alert}\nscore={score}\n")
print(f"alert={alert} score={score}")
