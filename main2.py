class IntegerStack:
    def __init__(self, capacity=10):
        self.stack = []
        self.capacity = capacity  # 設定堆疊容量上限（對應是否已滿的檢查）

    def is_empty(self):
        return len(self.stack) == 0

    def is_full(self):
        return len(self.stack) >= self.capacity

    def push(self, value):
        if self.is_full():
            print("錯誤：堆疊已滿，無法推入新元素！")
        else:
            self.stack.append(value)
            print(f"已推入：{value} (目前大小 {len(self.stack)})")

    def pop(self):
        if self.is_empty():
            print("錯誤：堆疊為空，無法彈出元素！")
        else:
            val = self.stack.pop()
            print(f"已彈出頂端元素：{val}")

    def peek(self):
        if self.is_empty():
            print("堆疊目前為空！")
        else:
            print(f"頂端元素為：{self.stack[-1]}")

    def display(self):
        if self.is_empty():
            print("堆疊目前為空！")
        else:
            print("堆疊內容（上面是頂端）：")
            # 由上往下顯示（從索引最大到最小）
            for i in range(len(self.stack) - 1, -1, -1):
                if i == len(self.stack) - 1:
                    print(f"{{{i}}} {self.stack[i]}  <- top")
                else:
                    print(f"{{{i}}} {self.stack[i]}")
            print("---- 底端 ----")

    def check_status(self):
        empty_status = "是" if self.is_empty() else "否"
        full_status = "是" if self.is_full() else "否"
        print(f"是否為空: {empty_status} / 是否已滿: {full_status}")

    def size(self):
        print(f"目前大小: {len(self.stack)}")

    def clear(self):
        self.stack.clear()
        print("堆疊已清空！")


def main():
    # 建立一個容量為 10 的整數堆疊
    stack = IntegerStack(capacity=10)

    while True:
        print("\n======== 整數堆疊選單 ========")
        print("1. Push ( 推入一個整數 )")
        print("2. Pop ( 彈出頂端 )")
        print("3. Peek ( 查看頂端 )")
        print("4. 顯示全部內容")
        print("5. 是否為空 / 是否已滿")
        print("6. 目前大小")
        print("7. 清空堆疊")
        print("0. 結束程式")
        
        choice = input("請選擇：").strip()
        
        if choice == '1':
            try:
                val = int(input("請輸入要推入的整數："))
                stack.push(val)
            except ValueError:
                print("請輸入有效的整數！")
        elif choice == '2':
            stack.pop()
        elif choice == '3':
            stack.peek()
        elif choice == '4':
            stack.display()
        elif choice == '5':
            stack.check_status()
        elif choice == '6':
            stack.size()
        elif choice == '7':
            stack.clear()
        elif choice == '0':
            print("結束程式。")
            break
        else:
            print("無效的選項，請重新輸入！")

if __name__ == "__main__":
    main()