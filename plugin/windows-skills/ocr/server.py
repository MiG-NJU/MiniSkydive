from skydive_agent.desktop_skills import serve
from skydive_agent.desktop_skills.vision import ocr


if __name__ == "__main__":
    serve("ocr", ocr, screen=True)
