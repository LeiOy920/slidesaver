import tkinter as tk

TITLE = "CourseCapture WGC Occlusion Test 7F31"
root = tk.Tk()
root.title(TITLE)
root.geometry("520x320+120+120")
canvas = tk.Canvas(root, bg="#20c060", highlightthickness=0)
canvas.pack(fill="both", expand=True)
root.mainloop()
