def fibonacci(count):
	sequence = []
	first, second = 0, 1

	for _ in range(count):
		sequence.append(first)
		first, second = second, first + second

	return sequence


def main():
	print("=== 費波那契數列 ===")
	print("數列從 0、1 開始；輸入項數，輸入 q 結束。")

	while True:
		user_input = input("請輸入要列出的項數：").strip()
		if user_input.lower() == "q":
			print("程式結束。")
			break

		try:
			count = int(user_input)
		except ValueError:
			print("輸入錯誤，請輸入整數。")
			continue

		if count < 0:
			print("項數不可為負數。")
			continue

		sequence = fibonacci(count)
		print(f"前 {count} 項：{sequence}")


if __name__ == "__main__":
	main()
