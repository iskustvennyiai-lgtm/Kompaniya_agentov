"""Класс-Пульт — точка входа: выбор режима «учитель» или «ученик»."""
import sys
import tkinter as tk


def choose():
    picked = []
    win = tk.Tk()
    win.title("Класс-Пульт")
    win.configure(bg="#161b26")
    win.resizable(False, False)
    tk.Label(win, text="КЛАСС-ПУЛЬТ", bg="#161b26", fg="#fff",
             font=("Segoe UI", 16, "bold")).pack(padx=40, pady=(20, 6))
    tk.Label(win, text="Кем работает этот компьютер?", bg="#161b26", fg="#8fa3bd").pack()
    for text, mode, color in (("👩‍🏫 Учитель", "teacher", "#2f855a"), ("🎓 Ученик", "agent", "#2b6cb0")):
        tk.Button(win, text=text, width=22, pady=6, bg=color, fg="#fff", relief="flat",
                  command=lambda m=mode: (picked.append(m), win.destroy())).pack(padx=40, pady=8)
    win.protocol("WM_DELETE_WINDOW", win.destroy)
    win.mainloop()
    return picked[0] if picked else None


if __name__ == "__main__":
    mode = next((a for a in sys.argv[1:] if a in ("teacher", "agent")), None) or choose()
    if mode == "teacher":
        import cp_teacher
        cp_teacher.main()
    elif mode == "agent":
        import cp_agent
        cp_agent.main()
