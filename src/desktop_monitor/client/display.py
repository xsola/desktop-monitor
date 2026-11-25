def contains_window(display: tuple[int, int, int, int], window: tuple[int, int, int, int]) -> bool:
    left, top, right, bottom = display
    x0, y0, x1, y1 = window
    return left <= x0 < x1 <= right and top <= y0 < y1 <= bottom
