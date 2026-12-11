# 測試 VS Code 與 Python 是否正常運作
print("=== 歡迎使用 VS Code 執行 Python！ ===")

# 1. 變數與基本運算
name = "學習者"
a = 15
b = 25
total = a + b

print(f"你好，{name}！")
print(f"計算結果：{a} + {b} = {total}")

# 2. 簡單的互動迴圈
print("\n--- 倒數計時測試 ---")
import time

for i in range(3, 0, -1):
    print(f"倒數 {i}...")
    time.sleep(1)

print("程式執行成功！")