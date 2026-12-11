def show_stack(stack, step, character, action):
	"""顯示目前處理步驟與堆疊內容。"""
	content = " ".join(stack) if stack else "空"
	print(f"第 {step} 步：讀到 {character} -> {action}")
	print(f"堆疊（底 -> 頂）：[ {content} ]")
	print("-" * 30)


def process_parentheses(text):
	stack = []
	pairs = {
		")": "(",
		"]": "[",
		"}": "{",
	}

	for step, character in enumerate(text, start=1):
		if character in "([{":
			stack.append(character)
			action = "左括號入堆疊"
		elif character in pairs:
			if stack and stack[-1] == pairs[character]:
				stack.pop()
				action = "與頂端左括號配對，兩者消掉"
			else:
				stack.append(character)
				action = "沒有可配對的左括號，右括號保留"
		else:
			action = "不是括號，忽略"

		show_stack(stack, step, character, action)

	return stack


def main():
	print("=== 括號配對堆疊 ===")
	print("輸入包含 ()、[]、{} 的字串；輸入 q 結束。")

	while True:
		text = input("請輸入括號：").strip()
		if text.lower() == "q":
			print("程式結束。")
			break

		stack = process_parentheses(text)
		result = " ".join(stack) if stack else "空"
		print(f"處理完成，未配對的括號（底 -> 頂）：[ {result} ]")


if __name__ == "__main__":
	main()
