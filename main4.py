def show_stack(stack):
	content = " ".join(str(value) for value in stack) if stack else "空"
	print(f"堆疊（底 -> 頂）：[ {content} ]")


def factorial_with_stack(number):
	stack = []

	print("\n=== 建立遞迴呼叫堆疊 ===")
	for value in range(number, 0, -1):
		stack.append(value)
		print(f"推入 {value}")
		show_stack(stack)

	result = 1
	print("\n=== 模擬遞迴返回並計算 ===")
	while stack:
		value = stack.pop()
		result *= value
		print(f"彈出 {value}，目前計算結果：{result}")
		show_stack(stack)

	return result


def main():
	print("=== 使用堆疊模擬遞迴計算階乘 ===")
	print("請輸入非負整數；輸入 q 結束。")

	while True:
		user_input = input("請輸入整數：").strip()
		if user_input.lower() == "q":
			print("程式結束。")
			break

		try:
			number = int(user_input)
		except ValueError:
			print("輸入錯誤，請輸入整數。")
			continue

		if number < 0:
			print("階乘只接受非負整數。")
			continue

		result = factorial_with_stack(number)
		print(f"{number}! = {result}\n")


if __name__ == "__main__":
	main()
