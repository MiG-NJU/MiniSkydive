from skydive_agent.desktop_skills import serve
from skydive_agent.desktop_skills.vision import annotate


if __name__ == "__main__":
    serve("annotate", annotate, screen=True)
