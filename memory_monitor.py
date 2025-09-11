import sys
import math
import gc
import ast
import tracemalloc
import ctypes
import random
from collections import defaultdict
from PyQt5.QtWidgets import *
from PyQt5.QtCore import Qt, QRectF, QLineF
from PyQt5.QtGui import *
from pympler import asizeof

# Настройки отладки
DEBUG_MODE = True
TRACK_MEMORY = True

# Подключение к Python C API
pythonapi = ctypes.PyDLL(None)

# Структуры из Python C API
class PyObject(ctypes.Structure):
    pass

PyObject._fields_ = [
    ('ob_refcnt', ctypes.c_ssize_t),
    ('ob_type', ctypes.POINTER(PyObject))
]

class PyArena(ctypes.Structure):
    pass

PyArena._fields_ = [
    ('pool_address', ctypes.c_void_p),
    ('nfreepools', ctypes.c_uint),
    ('ntotalpools', ctypes.c_uint),
    ('freepools', ctypes.POINTER(ctypes.c_void_p)),
    ('nextarena', ctypes.POINTER(PyArena)),
    ('prevarena', ctypes.POINTER(PyArena))
]

class PoolHeader(ctypes.Structure):
    _fields_ = [
        ('refcount', ctypes.c_uint),
        ('freeblock', ctypes.c_void_p),
        ('nextpool', ctypes.c_void_p),
        ('prevpool', ctypes.c_void_p),
        ('arenaindex', ctypes.c_uint),
        ('szidx', ctypes.c_uint),
        ('nextoffset', ctypes.c_uint),
        ('maxnextoffset', ctypes.c_uint)
    ]

# Получение информации о реальной структуре памяти
def get_size_classes():
    """Возвращает классы размеров для текущей системы"""
    if sys.maxsize > 2**32:  # 64-битная система
        return [16 * (i+1) for i in range(32)]  # 16..512 с шагом 16
    else:  # 32-битная система
        return [8 * (i+1) for i in range(64)]  # 8..512 с шагом 8

def get_memory_params():
    """Получаем реальные параметры памяти из Python C API"""
    return {
        'BLOCK_SIZE': 16 if sys.maxsize > 2**32 else 8,
        'POOL_SIZE': 4 * 1024,  # 4KB
        'ARENA_SIZE': 256 * 1024  # 256KB
    }

def get_arena_info():
    """Получаем информацию о реальных аренах"""
    try:
        if not hasattr(pythonapi, 'PyMem_GetArena'):
            return []

        pymem_getarena = pythonapi.PyMem_GetArena
        pymem_getarena.restype = ctypes.POINTER(PyArena)
        arena_ptr = pymem_getarena()

        if not arena_ptr:
            return []

        arenas = []
        arena = arena_ptr.contents

        while arena:
            try:
                arenas.append({
                    'address': ctypes.addressof(arena) if arena else 0,
                    'nfreepools': getattr(arena, 'nfreepools', 0),
                    'ntotalpools': getattr(arena, 'ntotalpools', 0),
                    'next': ctypes.addressof(arena.nextarena.contents) if arena.nextarena else 0,
                    'prev': ctypes.addressof(arena.prevarena.contents) if arena.prevarena else 0
                })

                if not arena.nextarena:
                    break

                arena = arena.nextarena.contents
            except Exception as e:
                print(f"Error processing arena: {e}")
                break

        return arenas
    except Exception as e:
        print(f"Error in get_arena_info: {e}")
        return []

# Классы для визуализации
class MemoryBlock(QGraphicsRectItem):
    def __init__(self, x, y, width, height, obj_info=None, parent=None):
        super().__init__(x, y, width, height, parent)
        self.obj_info = obj_info
        self.setAcceptHoverEvents(True)
        self.setToolTip(self.create_tooltip())
        self.normal_pen = QPen(Qt.black, 1)
        self.hover_pen = QPen(Qt.red, 2)
        self.setPen(self.normal_pen)

    def hoverEnterEvent(self, event):
        self.setPen(self.hover_pen)
        QToolTip.showText(QCursor.pos(), self.toolTip())
        super().hoverEnterEvent(event)

    def hoverLeaveEvent(self, event):
        self.setPen(self.normal_pen)
        super().hoverLeaveEvent(event)

    def create_tooltip(self):
        if not self.obj_info:
            return "Free block"

        tooltip = f"Type: {self.obj_info.get('type', 'Unknown')}\n"
        tooltip += f"Size: {self.obj_info.get('size', 0)} bytes\n"
        tooltip += f"Blocks: {self.obj_info.get('blocks', 1)}\n"

        if 'value' in self.obj_info:
            try:
                tooltip += f"Value: {str(self.obj_info['value'])[:100]}\n"
            except Exception as e:
                tooltip += f"Value: [Error displaying: {str(e)}]\n"

        if 'arena_info' in self.obj_info and self.obj_info['arena_info']:
            tooltip += f"\nArena: {hex(self.obj_info['arena_info'].get('address', 0))}\n"
            tooltip += f"Pools: {self.obj_info['arena_info'].get('ntotalpools', 'N/A')}\n"
            tooltip += f"Free pools: {self.obj_info['arena_info'].get('nfreepools', 'N/A')}"

        return tooltip

class FreeBlock(QGraphicsRectItem):
    def __init__(self, x, y, width, height, block_info=None, parent=None):
        super().__init__(x, y, width, height, parent)
        self.setBrush(QBrush(QColor("#FFFFFF")))
        self.setPen(QPen(Qt.green, 1))

        # Упрощенный tooltip без сложной логики
        next_val = block_info.get('next') if isinstance(block_info, dict) else None
        self.setToolTip(f"Free block\nNext: {next_val}")

class PoolLink(QGraphicsLineItem):
    def __init__(self, pool1, pool2, cls_idx):
        x1 = pool1.x() + pool1.rect().width()
        y1 = pool1.y() + pool1.rect().height()/2
        x2 = pool2.x()
        y2 = pool2.y() + pool2.rect().height()/2
        super().__init__(x1, y1, x2, y2)
        self.setPen(QPen(QColor("#555555"), 1, Qt.DashLine))
        self.cls_idx = cls_idx
        self.setToolTip(f"Linked pools of class {cls_idx}")

class InteractiveCanvas(QGraphicsView):
    def __init__(self, scene, parent, app):
        super().__init__(scene, parent)
        self.app = app
        self.view_mode = "arenas"  # arenas | arena | pool
        self.selected_arena = None
        self.selected_pool = None
        self.setStyleSheet("background:#F5F5F5;")
        self.setSceneRect(0, 0, 1000, 700)
        self.scale(1.2, 1.2)
        self.setRenderHint(QPainter.Antialiasing)
        self._zoom = 0
        self.setTransformationAnchor(QGraphicsView.AnchorUnderMouse)
        self.setResizeAnchor(QGraphicsView.AnchorUnderMouse)
        self.setDragMode(QGraphicsView.ScrollHandDrag)

    def wheelEvent(self, event):
        zoom_factor = 1.25
        if event.angleDelta().y() > 0:
            self.scale(zoom_factor, zoom_factor)
            self._zoom += 1
        else:
            self.scale(1 / zoom_factor, 1 / zoom_factor)
            self._zoom -= 1

    def mousePressEvent(self, event):
        if event.button() == Qt.LeftButton:
            pos = self.mapToScene(event.pos())
            item = self.scene().itemAt(pos, self.transform())

            if isinstance(item, QGraphicsTextItem):
                if "Arena" in item.toPlainText() and self.view_mode == "arena":
                    self.view_mode = "arenas"
                    self.selected_arena = None
                    self.app.repaint_heap()
                    return
                elif "Pool" in item.toPlainText() and self.view_mode == "pool":
                    self.view_mode = "arena"
                    self.selected_pool = None
                    self.app.repaint_heap()
                    return

        super().mousePressEvent(event)

    def mouseDoubleClickEvent(self, event):
        pos = self.mapToScene(event.pos())
        item = self.scene().itemAt(pos, self.transform())

        if isinstance(item, (MemoryBlock, FreeBlock)) and hasattr(item, 'obj_info'):
            details = ObjectDetailsWindow(item.obj_info, self)
            details.exec_()
            return

        tip = item.toolTip() if item else ""

        if self.view_mode == "arenas" and tip and "Arena" in tip:
            try:
                self.selected_arena = int(tip.split()[1]) - 1
                self.view_mode = "arena"
                self.app.repaint_heap()
            except (ValueError, IndexError):
                pass
            return

        if self.view_mode == "arena" and tip and "Pool" in tip:
            try:
                self.selected_pool = int(tip.split()[1]) - 1
                self.view_mode = "pool"
                self.app.repaint_heap()
            except (ValueError, IndexError):
                pass
            return

        super().mouseDoubleClickEvent(event)

class MemoryMonitorApp(QMainWindow):
    def __init__(self):
        super().__init__()
        self.setWindowTitle("Python Memory Visualizer - Internal Memory Structure")
        self.setMinimumSize(1200, 800)

        # Получаем параметры памяти
        mem_params = get_memory_params()
        self.BLOCK_SIZE = mem_params['BLOCK_SIZE']
        self.POOL_SIZE = mem_params['POOL_SIZE']
        self.ARENA_SIZE = mem_params['ARENA_SIZE']
        self.POOLS_PER_ARENA = self.ARENA_SIZE // self.POOL_SIZE
        self.SIZE_CLASSES = get_size_classes()

        # Инициализация tracemalloc
        tracemalloc.start(25)

        # Структуры памяти
        self.objects = []
        self.usedpools = [{'next': None, 'prev': None, 'size_class': i} for i in range(len(self.SIZE_CLASSES))]
        self.freepools = []
        self.arenas = []
        self.raw_allocations = []
        self.type_colors = self.create_type_colors()
        self.debug_info = []

        if hasattr(self, 'view'):
            self.view.view_mode = "arenas"
            self.view.selected_arena = None
            self.view.selected_pool = None

        # Инициализация GUI
        self.init_ui()
        self.init_memory_structures()
        self.update_memory_info()

    def create_type_colors(self):
        return {
            "Int": QColor("#FF6B6B"),
            "Float": QColor("#4ECDC4"),
            "Complex": QColor("#2ECC71"),
            "String": QColor("#45B7D1"),
            "Bytes": QColor("#E74C3C"),
            "Bytearray": QColor("#F1C40F"),
            "List": QColor("#96CEB4"),
            "Dict": QColor("#FFEEAD"),
            "Tuple": QColor("#D4A5A5"),
            "Set": QColor("#9B59B6"),
            "Frozenset": QColor("#8E44AD"),
            "Bool": QColor("#3498DB"),
            "NoneType": QColor("#7F8C8D"),
            "Range": QColor("#1ABC9C"),
            "Slice": QColor("#16A085"),
            "Function": QColor("#27AE60"),
            "Class": QColor("#2980B9"),
            "Object": QColor("#95A5A6"),
            "Other": QColor("#95A5A6")
        }

    def init_ui(self):
        self.main = QWidget()
        self.setCentralWidget(self.main)
        main_lo = QHBoxLayout(self.main)

        # Левая панель управления
        left = QWidget()
        left.setFixedWidth(300)
        left_lo = QVBoxLayout(left)

        # Информация о памяти
        self.memory_info = QLabel("Memory Information")
        self.memory_info.setStyleSheet("font-size:14px;font-weight:bold;")
        left_lo.addWidget(self.memory_info)

        self.mem_stats = QLabel()
        self.mem_stats.setStyleSheet("font-size:12px;")
        left_lo.addWidget(self.mem_stats)

        left_lo.addSpacing(10)

        # Создание объектов
        create_group = QGroupBox("Create Objects")
        create_layout = QGridLayout(create_group)

        types = [
            ("Int", lambda: 42),
            ("Float", lambda: 3.14),
            ("Complex", lambda: complex(3, 4)),
            ("String", lambda: "Hello Python!"),
            ("Bytes", lambda: b"bytes"),
            ("Bytearray", lambda: bytearray(b"bytearray")),
            ("List", lambda: [1, 2, 3]),
            ("Tuple", lambda: (1, 2, 3)),
            ("Dict", lambda: {"key": "value"}),
            ("Set", lambda: {1, 2, 3}),
            ("Frozenset", lambda: frozenset({1, 2, 3})),
            ("Bool", lambda: True),
            ("NoneType", lambda: None),
            ("Range", lambda: range(10)),
            ("Slice", lambda: slice(1, 10, 2)),
            ("Function", lambda: lambda x: x+1),
            ("Class", lambda: type("MyClass", (), {})),
            ("Object", lambda: object()),
        ]

        for i, (name, func) in enumerate(types):
            btn = QPushButton(name)
            btn.setStyleSheet("padding:6px;font-size:12px;")
            btn.clicked.connect(lambda _, f=func, n=name: self.create_object(f, n))
            create_layout.addWidget(btn, i // 2, i % 2)

        left_lo.addWidget(create_group)

        # Управление объектами
        manage_group = QGroupBox("Object Management")
        manage_layout = QVBoxLayout(manage_group)

        self.del_btn = QPushButton("Delete Selected")
        self.del_btn.setStyleSheet("background:#E74C3C;color:white;padding:8px;")
        self.del_btn.clicked.connect(self.delete_object)
        manage_layout.addWidget(self.del_btn)

        self.ins_btn = QPushButton("Modify Selected")
        self.ins_btn.setStyleSheet("background:#2ECC71;color:white;padding:8px;")
        self.ins_btn.clicked.connect(self.modify_object)
        manage_layout.addWidget(self.ins_btn)

        self.clr_btn = QPushButton("Clear All")
        self.clr_btn.setStyleSheet("background:#34495E;color:white;padding:8px;")
        self.clr_btn.clicked.connect(self.clear_all)
        manage_layout.addWidget(self.clr_btn)

        left_lo.addWidget(manage_group)

        # Навигация по памяти
        nav_group = QGroupBox("Memory Navigation")
        nav_layout = QVBoxLayout(nav_group)

        self.back_btn = QPushButton("Back")
        self.back_btn.setStyleSheet("padding:8px;")
        self.back_btn.clicked.connect(self.navigate_back)
        nav_layout.addWidget(self.back_btn)

        self.reset_view_btn = QPushButton("Reset View")
        self.reset_view_btn.setStyleSheet("padding:8px;")
        self.reset_view_btn.clicked.connect(self.reset_view)
        nav_layout.addWidget(self.reset_view_btn)

        # Отладочные функции
        debug_group = QGroupBox("Debug Tools")
        debug_layout = QVBoxLayout(debug_group)

        self.trace_btn = QPushButton("Show Allocation Traces")
        self.trace_btn.setStyleSheet("padding:8px;")
        self.trace_btn.clicked.connect(self.show_tracemalloc)
        debug_layout.addWidget(self.trace_btn)

        self.refs_btn = QPushButton("Show Reference Info")
        self.refs_btn.setStyleSheet("padding:8px;")
        self.refs_btn.clicked.connect(self.show_ref_counts)
        debug_layout.addWidget(self.refs_btn)

        self.ref_chain_btn = QPushButton("Show Reference Chain")
        self.ref_chain_btn.setStyleSheet("padding:8px;")
        self.ref_chain_btn.clicked.connect(self.show_reference_chain)
        debug_layout.addWidget(self.ref_chain_btn)

        self.gc_stats_btn = QPushButton("GC Statistics")
        self.gc_stats_btn.setStyleSheet("padding:8px;")
        self.gc_stats_btn.clicked.connect(self.show_gc_stats)
        debug_layout.addWidget(self.gc_stats_btn)

        self.debug_btn = QPushButton("Debug Memory")
        self.debug_btn.setStyleSheet("padding:8px;")
        self.debug_btn.clicked.connect(self.debug_memory)
        debug_layout.addWidget(self.debug_btn)

        nav_layout.addWidget(debug_group)
        left_lo.addWidget(nav_group)
        left_lo.addStretch()

        # Правая часть с табами
        tabs = QTabWidget()

        # Tab 1 - список объектов
        tab1 = QWidget()
        tab1_layout = QVBoxLayout(tab1)

        self.list_w = QListWidget()
        self.list_w.setStyleSheet("font-family: monospace;")
        self.list_w.setSelectionMode(QAbstractItemView.ExtendedSelection)

        self.mem_lbl = QLabel("Total: 0 KB")
        self.mem_lbl.setStyleSheet("font-size:15px;font-weight:bold;")

        tab1_layout.addWidget(self.mem_lbl)
        tab1_layout.addWidget(self.list_w)

        # Tab 2 - визуализация кучи
        self.scene = QGraphicsScene()
        self.view = InteractiveCanvas(self.scene, None, self)

        tab2 = QWidget()
        tab2_layout = QVBoxLayout(tab2)
        tab2_layout.addWidget(self.view)

        tabs.addTab(tab1, "Objects List")
        tabs.addTab(tab2, "Memory Structure")

        main_lo.addWidget(left)
        main_lo.addWidget(tabs)

    def init_memory_structures(self):
        """Инициализирует структуры памяти на основе реальных данных"""
        arena_info = get_arena_info()
        for arena in arena_info:
            self.arenas.append({
                'address': arena['address'],
                'nfreepools': arena['nfreepools'],
                'ntotalpools': arena['ntotalpools'],
                'pools': [],
                'next': arena['next'],
                'prev': arena['prev']
            })

        # Инициализация usedpools как двусвязных списков
        for i in range(len(self.SIZE_CLASSES)):
            self.usedpools[i] = {
                'next': None,
                'prev': None,
                'size_class': i,
                'blocks': []
            }

        # Создаем несколько тестовых пулов для демонстрации
        for i in range(3):  # Создаем 3 арены для демонстрации
            arena = self.create_new_arena()
            for cls_idx in random.sample(range(len(self.SIZE_CLASSES)), 5):  # 5 случайных классов на арену
                self.allocate_new_pool(cls_idx, arena)

    # Методы работы с памятью
    def pymalloc_alloc(self, size):
        """Аллокация памяти через pymalloc"""
        if size > 512:
            return self.raw_alloc(size)

        try:
            cls_idx = next(i for i, sz in enumerate(self.SIZE_CLASSES) if sz >= size)
        except StopIteration:
            return None

        # 1. Try to allocate from existing pool
        pool = self.find_available_pool(cls_idx)
        if pool is not None:
            block = self.allocate_from_pool(pool, cls_idx)
            if block is not None:
                return block

        # 2. If no available pool, create a new one
        try:
            block = self.allocate_new_pool(cls_idx)
            if block is not None:
                return block
        except Exception as e:
            print(f"Failed to allocate new pool: {e}")
            return None

        # 3. Fallback to raw allocation if pymalloc fails
        return self.raw_alloc(size)

    def pymalloc_free(self, obj_info):
        """Освобождение памяти через pymalloc"""
        if obj_info.get('type') == 'raw':
            self.raw_free(obj_info)
            return

        pool = obj_info.get('pool')
        if not pool:
            return

        # Находим блок в пуле
        block_idx = next((i for i, b in enumerate(pool['blocks'])
                         if b and b['address'] == obj_info['address']), None)
        if block_idx is None:
            return

        # Освобождаем блок
        pool['blocks'][block_idx] = None
        pool['freeblocks'] += 1

        # Обновляем freeblock список
        if 'freeblock' not in pool:
            pool['freeblock'] = {'next': None}

        # Добавляем блок в начало freeblock списка
        block_info = {
            'address': obj_info['address'],
            'next': pool['freeblock']['next']
        }
        pool['freeblock']['next'] = block_info

        # Если пул был заполнен, возвращаем его в usedpools
        if pool['state'] == 'full':
            self.move_to_used_list(pool, pool['size_class'])
        elif pool['freeblocks'] == len(pool['blocks']):
            self.move_to_empty_list(pool)

    def raw_alloc(self, size):
        """Выделение памяти напрямую из кучи"""
        obj_id = random.randint(0, 2**64)
        alloc_info = {
            'address': obj_id,
            'size': size,
            'type': 'raw',
            'arena': None,
            'pool': None,
            'size_class': -1  # Добавляем значение по умолчанию
        }

        if TRACK_MEMORY:
            self.debug_info.append(f"Allocated raw block: {alloc_info}")

        return alloc_info

    def raw_free(self, obj_info):
        """Освобождение raw-блока"""
        if TRACK_MEMORY:
            self.debug_info.append(f"Freed raw block: {obj_info}")
        self.raw_allocations = [a for a in self.raw_allocations
                              if a['address'] != obj_info['address']]

    def find_available_pool(self, cls_idx):
        """Находит доступный пул для класса размеров"""
        pool = self.usedpools[cls_idx]['next']
        while pool:
            if pool['freeblocks'] > 0:
                return pool
            pool = pool['next']
        return None

    def allocate_from_pool(self, pool, cls_idx):
        """Выделяет блок из существующего пула или возвращает None."""
        block_size = self.SIZE_CLASSES[cls_idx]

        # 1. Быстрый путь через freeblock-список
        free_head = pool.get('freeblock', {}).get('next')
        if free_head:
            block_idx = next(
                (i for i, b in enumerate(pool['blocks']) if b and b['address'] == free_head['address']),
                None
            )
            if block_idx is not None:
                pool['freeblock']['next'] = free_head['next']
            else:
                return None
        else:
            # 2. Поиск первого свободного слота
            try:
                block_idx = next(i for i, b in enumerate(pool['blocks']) if b is None)
            except StopIteration:
                return None  # пул заполнен

        # 3. Формируем дескриптор блока
        block_id = f"{pool['arena']['address']}_{pool['index']}_{block_idx}"
        block_info = {
            'address': block_id,
            'size': block_size,
            'size_class': cls_idx,
            'arena': pool['arena'],
            'pool': pool,
            'index': block_idx
        }

        # После создания block_info добавляем информацию о пуле
        block_info['pool'] = pool
        block_info['index'] = block_idx

        # Обновляем состояние пула
        pool['blocks'][block_idx] = block_info
        pool['freeblocks'] -= 1
        if pool['freeblocks'] == 0:
            self.move_to_full_list(pool, cls_idx)

        if DEBUG_MODE:
            self.debug_info.append(f"Allocated block: {block_info}")

        return block_info

    def update_memory_info(self):
        gc.collect()
        total_size = sum(d['size'] for d in self.objects)  # d['size'] уже есть
        self.mem_lbl.setText(f"Total: {total_size/1024:.2f} KB")

        self.list_w.clear()
        for idx, d in enumerate(self.objects):
            item = QListWidgetItem(
                f"{idx:3d} | {d['type']:10s} | {d['size']:6d} B | sys: {sys.getsizeof(d['obj']):4d} B"
            )
            color = self.type_colors.get(d['type'], self.type_colors["Other"])
            item.setBackground(color)
            self.list_w.addItem(item)

        self.repaint_heap()
        self.update_back_button_state()

    def allocate_new_pool(self, cls_idx, arena=None):
        """Выделяет новый пул для класса размеров"""
        if not arena:
            arena = self.find_available_arena()
            if not arena:
                arena = self.create_new_arena()

        block_size = self.SIZE_CLASSES[cls_idx]
        blocks_count = self.POOL_SIZE // block_size

        pool = {
            'arena': arena,
            'size_class': cls_idx,
            'blocks': [None] * blocks_count,
            'freeblocks': blocks_count,
            'next': None,
            'prev': None,
            'state': 'empty',
            'index': len(arena['pools']),
            'freeblock': {'next': None}  # Инициализация freeblock списка
        }

        # Инициализация freeblock списка - связываем все блоки
        prev_block = None
        for i in range(blocks_count):
            block_id = f"{arena['address']}_{pool['index']}_{i}"
            block_info = {
                'address': block_id,
                'next': None
            }
            if prev_block:
                prev_block['next'] = block_id
            else:
                pool['freeblock']['next'] = block_id
            prev_block = block_info

        self.add_to_usedpools(pool, cls_idx)
        arena['pools'].append(pool)
        arena['nfreepools'] -= 1

        if DEBUG_MODE:
            self.debug_info.append(f"Created new pool: {pool}")

        return self.allocate_from_pool(pool, cls_idx)

    def find_available_arena(self):
        """Находит арену со свободными пулами"""
        for arena in self.arenas:
            if arena['nfreepools'] > 0:
                return arena
        return None

    def create_new_arena(self):
        """Создает новую арену"""
        arena_info = {
            'address': random.randint(0, 2**64),
            'nfreepools': self.POOLS_PER_ARENA,
            'ntotalpools': self.POOLS_PER_ARENA,
            'pools': [],
            'next': None,
            'prev': None
        }

        # Добавляем в список арен
        if self.arenas:
            arena_info['prev'] = self.arenas[-1]
            self.arenas[-1]['next'] = arena_info

        self.arenas.append(arena_info)

        if DEBUG_MODE:
            self.debug_info.append(f"Created new arena: {arena_info}")

        return arena_info

    def add_to_usedpools(self, pool, cls_idx):
        """Добавляет пул в usedpools"""
        pool['next'] = self.usedpools[cls_idx]['next']
        if pool['next']:
            pool['next']['prev'] = pool
        pool['prev'] = self.usedpools[cls_idx]
        self.usedpools[cls_idx]['next'] = pool
        pool['state'] = 'partial'

    def move_to_full_list(self, pool, cls_idx):
        """Перемещает пул в список заполненных"""
        if pool['prev']:
            pool['prev']['next'] = pool['next']
        if pool['next']:
            pool['next']['prev'] = pool['prev']
        pool['state'] = 'full'

    def move_to_used_list(self, pool, cls_idx):
        """Возвращает пул в usedpools"""
        self.add_to_usedpools(pool, cls_idx)
        pool['state'] = 'partial'

    def move_to_empty_list(self, pool):
        """Перемещает пул в список свободных"""
        if pool['prev']:
            pool['prev']['next'] = pool['next']
        if pool['next']:
            pool['next']['prev'] = pool['prev']
        pool['state'] = 'empty'
        self.freepools.append(pool)

    # Методы визуализации
    def repaint_heap(self):
        self.scene.clear()
        y = 20

        if not hasattr(self.view, 'view_mode'):
            return

        if self.view.view_mode == "arenas":
            self.draw_arenas_overview(y)
        elif self.view.view_mode == "arena":
            # Use the selected_arena from the view, not the app
            if self.view.selected_arena is None or self.view.selected_arena >= len(self.arenas):
                self.view.view_mode = "arenas"
                self.view.selected_arena = None
                self.draw_arenas_overview(y)
            else:
                self.draw_single_arena(y)
        elif self.view.view_mode == "pool":
            # Similar check for pool
            if (self.view.selected_arena is None or
                self.view.selected_arena >= len(self.arenas) or
                self.view.selected_pool is None):
                self.view.view_mode = "arena"
                self.view.selected_pool = None
                self.draw_single_arena(y)
            else:
                self.draw_single_pool(y)

    def draw_arenas_overview(self, y):
        title = QGraphicsTextItem("Memory Arenas Overview")
        title.setPos(20, y)
        title.setFont(QFont("Arial", 16, QFont.Bold))
        self.scene.addItem(title)
        y += 40

        info = QGraphicsTextItem(
            f"Block size: {self.BLOCK_SIZE} B | "
            f"Pool size: {self.POOL_SIZE/1024:.1f} KB | "
            f"Arena size: {self.ARENA_SIZE/1024:.1f} KB | "
            f"Total arenas: {len(self.arenas)}")
        info.setPos(20, y)
        info.setFont(QFont("Arial", 10))
        self.scene.addItem(info)
        y += 30

        # Рисуем арены
        for arena_idx, arena in enumerate(self.arenas):
            self.draw_arena(arena_idx, arena, 20, y)
            y += 120

        # Рисуем большие объекты
        if self.raw_allocations:
            self.draw_raw_allocations(y)
            y += 100

        # Рисуем статистику по классам размеров
        self.draw_size_classes_stats(y)
        y += 100

        # Рисуем отладочную информацию
        if DEBUG_MODE:
            self.draw_debug_info(y)
            y += 100

        self.view.setSceneRect(0, 0, 800, y+50)

    def draw_arena(self, arena_idx, arena, x, y):
        # Прямоугольник арены
        arena_width = 600
        arena_height = 100
        r = QGraphicsRectItem(x, y, arena_width, arena_height)

        if arena['nfreepools'] == arena['ntotalpools']:
            r.setBrush(QBrush(QColor("#D3D3D3")))  # Свободная арена
        else:
            r.setBrush(QBrush(QColor("#A9A9A9")))  # Используемая арена

        r.setPen(QPen(Qt.black, 2))
        r.setToolTip(f"Arena {arena_idx+1}\n"
                    f"Pools: {arena['ntotalpools']} total, {arena['nfreepools']} free\n"
                    f"Address: {hex(arena['address'])}")
        self.scene.addItem(r)

        # Заголовок арены
        txt = QGraphicsTextItem(f"Arena {arena_idx+1}")
        txt.setPos(x+10, y+10)
        txt.setFont(QFont("Arial", 14, QFont.Bold))
        self.scene.addItem(txt)

        # Информация о пулах
        info_text = (f"Pools: {arena['ntotalpools']} total\n"
                    f"Free pools: {arena['nfreepools']}\n"
                    f"Used classes: {len(set(p['size_class'] for p in arena['pools']))}")
        info = QGraphicsTextItem(info_text)
        info.setPos(x+10, y+30)
        info.setFont(QFont("Arial", 10))
        self.scene.addItem(info)

        # Рисуем пулы внутри арены
        pool_x = x + 200
        pools_to_show = arena['pools'][:10]  # Показываем первые 10 пулов
        for i, pool in enumerate(pools_to_show):
            self.draw_pool(pool_x + i*40, y+20, pool)

        # Рисуем связи между пулами одного класса
        self.draw_pool_links(arena)

    def draw_pool(self, x, y, pool):
        # Определяем цвет и состояние
        color = self.get_size_class_color(pool['size_class'])
        if pool['state'] == 'empty':
            color = color.lighter(150)
        elif pool['state'] == 'full':
            color = color.darker(120)

        # Рисуем пул
        pool_width = 30
        pool_height = 60
        pool_rect = QGraphicsRectItem(x, y, pool_width, pool_height)
        pool_rect.setBrush(QBrush(color))
        pool_rect.setPen(QPen(Qt.black, 1))

        # Сохраняем данные пула для связей
        pool_rect.pool_data = pool

        tooltip = (f"Pool {pool['index']}\n"
                  f"Class {pool['size_class']} ({self.SIZE_CLASSES[pool['size_class']]} B)\n"
                  f"Blocks: {len(pool['blocks'])-pool['freeblocks']}/{len(pool['blocks'])}\n"
                  f"State: {pool['state']}")
        pool_rect.setToolTip(tooltip)
        self.scene.addItem(pool_rect)

        # Подписываем класс размера
        label = QGraphicsTextItem(str(pool['size_class']))
        label.setPos(x+5, y+20)
        label.setFont(QFont("Arial", 8))
        self.scene.addItem(label)

        # Статус пула
        status = QGraphicsTextItem(pool['state'][0].upper())
        status.setPos(x+10, y+40)
        status.setFont(QFont("Arial", 8, QFont.Bold))
        self.scene.addItem(status)

    def draw_pool_links(self, arena):
        """Рисует связи между пулами одного класса в арене"""
        # Группируем пулы по классам размеров
        pools_by_class = defaultdict(list)
        for pool in arena['pools']:
            pools_by_class[pool['size_class']].append(pool)

        # Рисуем связи для классов с несколькими пулами
        for cls_idx, pools in pools_by_class.items():
            if len(pools) > 1:
                # Сортируем пулы по порядку в памяти (упрощенно)
                pools.sort(key=lambda p: p['index'])

                # Рисуем связи между пулами
                for i in range(len(pools)-1):
                    # Находим графические элементы пулов
                    pool1_item = None
                    pool2_item = None
                    for item in self.scene.items():
                        if hasattr(item, 'pool_data') and item.pool_data in pools:
                            if item.pool_data == pools[i]:
                                pool1_item = item
                            elif item.pool_data == pools[i+1]:
                                pool2_item = item

                            if pool1_item and pool2_item:
                                break

                    if pool1_item and pool2_item:
                        # Рисуем линию связи
                        line = PoolLink(pool1_item, pool2_item, cls_idx)
                        self.scene.addItem(line)

                        # Подпись для первого пула в цепочке
                        if i == 0:
                            label = QGraphicsTextItem(f"Class {cls_idx}")
                            label.setPos(pool1_item.x() + pool1_item.rect().width() + 5,
                                        pool1_item.y() + pool1_item.rect().height()/2 - 10)
                            label.setFont(QFont("Arial", 8))
                            self.scene.addItem(label)

    def draw_single_arena(self, y):
        # Получаем выбранную арену из view
        if not hasattr(self.view, 'selected_arena') or self.view.selected_arena is None:
            self.view.view_mode = "arenas"
            self.repaint_heap()
            return

        arena_idx = self.view.selected_arena
        if arena_idx >= len(self.arenas):
            self.view.view_mode = "arenas"
            self.view.selected_arena = None
            self.repaint_heap()
            return

        arena = self.arenas[arena_idx]
        x = 20

        # Заголовок (исправленная строка)
        title = QGraphicsTextItem(f"Arena {arena_idx+1} - Pools Detail")
        title.setPos(x, y)
        title.setFont(QFont("Arial", 16, QFont.Bold))
        self.scene.addItem(title)
        y += 40

        # Информация об арене
        info = QGraphicsTextItem(
            f"Address: {hex(arena['address'])}\n"
            f"Pools: {arena['ntotalpools']} total, {arena['nfreepools']} free\n"
            f"Size: {self.ARENA_SIZE/1024:.1f} KB")
        info.setPos(x, y)
        info.setFont(QFont("Arial", 10))
        self.scene.addItem(info)
        y += 60

        # Рисуем пулы
        pools_per_row = 5
        pool_x = x
        for i, pool in enumerate(arena['pools']):
            if i > 0 and i % pools_per_row == 0:
                pool_x = x
                y += 100

            self.draw_pool_detail(pool_x, y, pool)
            pool_x += 120

        y += 150

        # Рисуем freeblock списки для пулов
        for pool in arena['pools'][:3]:  # Показываем для первых 3 пулов
            self.draw_freeblock_list(pool, x, y)
            y += 100

        self.view.setSceneRect(0, 0, 800, y+50)

    def draw_pool_detail(self, x, y, pool):
        # Основной прямоугольник пула
        pool_width = 100
        pool_height = 80
        pool_rect = QGraphicsRectItem(x, y, pool_width, pool_height)
        pool_rect.setBrush(QBrush(self.get_size_class_color(pool['size_class'])))
        pool_rect.setPen(QPen(Qt.black, 1))
        pool_rect.setToolTip(f"Pool {pool['index']}\nClass {pool['size_class']}\nState: {pool['state']}")
        self.scene.addItem(pool_rect)

        # Заголовок
        title = QGraphicsTextItem(f"Pool {pool['index']}")
        title.setPos(x+5, y+5)
        title.setFont(QFont("Arial", 8, QFont.Bold))
        self.scene.addItem(title)

        # Информация о блоках
        info = QGraphicsTextItem(
            f"Class: {pool['size_class']}\n"
            f"Blocks: {len(pool['blocks'])-pool['freeblocks']}/{len(pool['blocks'])}\n"
            f"State: {pool['state']}")
        info.setPos(x+5, y+25)
        info.setFont(QFont("Arial", 7))
        self.scene.addItem(info)

        # Мини-визуализация блоков
        block_size = 5
        blocks_per_row = 10
        bx = x + 5
        by = y + 60
        for i in range(min(20, len(pool['blocks']))):
            if i > 0 and i % blocks_per_row == 0:
                bx = x + 5
                by += block_size + 2

            block_data = pool['blocks'][i]

            if block_data is None:
                # Свободный блок
                free_info = {'next': None}
                if i == 0 and 'freeblock' in pool:
                    free_info['next'] = pool['freeblock'].get('next')

                block = FreeBlock(bx, by, block_size, block_size, free_info)
                self.scene.addItem(block)
            else:
                # Занятый блок - добавляем полную информацию
                block = MemoryBlock(bx, by, block_size, block_size, block_data)
                color = self.type_colors.get(block_data.get('type', 'Other'), QColor("#333333"))
                block.setBrush(QBrush(color))
                self.scene.addItem(block)

                # Подпись типа
                if block_size > 15:
                    label = QGraphicsTextItem(block_data.get('type', '?')[0])
                    label.setPos(bx + 5, by + 5)
                    label.setFont(QFont("Arial", 8))
                    self.scene.addItem(label)

            bx += block_size + 2

    def draw_freeblock_list(self, pool, x, y):
        """Визуализирует freeblock список пула"""
        if 'freeblock' not in pool:
            return

        # Заголовок
        title = QGraphicsTextItem(f"Freeblock list for Pool {pool['index']} (Class {pool['size_class']})")
        title.setPos(x, y)
        title.setFont(QFont("Arial", 10, QFont.Bold))
        self.scene.addItem(title)
        y += 20

        # Рисуем freeblock список
        current = pool['freeblock']['next']
        items = []
        max_items = 10  # Ограничиваем количество отображаемых блоков

        while current and len(items) < max_items:
            items.append(current)
            current = current.get('next') if isinstance(current, dict) else None

        # Рисуем блоки
        block_x = x
        block_y = y
        block_size = 30

        for i, block in enumerate(items):
            if i > 0 and i % 5 == 0:
                block_x = x
                block_y += block_size + 10

            # Передаем только необходимую информацию
            block_info = {'next': block.get('next') if isinstance(block, dict) else None}
            rect = FreeBlock(block_x, block_y, block_size, block_size, block_info)
            self.scene.addItem(rect)

            # Стрелка к следующему блоку
            if i < len(items) - 1:
                arrow = QGraphicsLineItem(
                    block_x + block_size, block_y + block_size/2,
                    block_x + block_size + 20, block_y + block_size/2)
                arrow.setPen(QPen(Qt.green, 2))
                self.scene.addItem(arrow)

                # Номер следующего блока
                if i == 0:
                    label = QGraphicsTextItem(f"Next: {block['next']}")
                    label.setPos(block_x + block_size + 25, block_y + block_size/2 - 10)
                    label.setFont(QFont("Arial", 7))
                    self.scene.addItem(label)

            block_x += block_size + 30

        if len(items) == max_items and current:
            more = QGraphicsTextItem("... more blocks ...")
            more.setPos(block_x, block_y)
            more.setFont(QFont("Arial", 7))
            self.scene.addItem(more)

    def draw_single_pool(self, y):
        if not hasattr(self.view, 'selected_arena') or self.view.selected_arena is None:
            self.view.view_mode = "arenas"
            self.repaint_heap()
            return

        arena_idx = self.view.selected_arena
        if arena_idx >= len(self.arenas):
            self.view.view_mode = "arenas"
            self.view.selected_arena = None
            self.repaint_heap()
            return

        arena = self.arenas[arena_idx]

        if not hasattr(self.view, 'selected_pool') or self.view.selected_pool is None:
            self.view.view_mode = "arena"
            self.repaint_heap()
            return

        pool_idx = self.view.selected_pool
        if pool_idx >= len(arena['pools']):
            self.view.view_mode = "arena"
            self.view.selected_pool = None
            self.repaint_heap()
            return

        pool = arena['pools'][pool_idx]
        x = 20

        # Заголовок
        title = QGraphicsTextItem(f"Pool {pool_idx+1} in Arena {arena_idx+1}")
        title.setPos(x, y)
        title.setFont(QFont("Arial", 16, QFont.Bold))
        self.scene.addItem(title)
        y += 40

        # Информация о пуле
        info = QGraphicsTextItem(
            f"Class: {pool['size_class']} ({self.SIZE_CLASSES[pool['size_class']]} B)\n"
            f"Blocks: {len(pool['blocks'])} total, {pool['freeblocks']} free\n"
            f"State: {pool['state']}\n"
            f"Arena: {hex(arena['address'])}")
        info.setPos(x, y)
        info.setFont(QFont("Arial", 10))
        self.scene.addItem(info)
        y += 80

        # Визуализация всех блоков
        block_size = 20
        blocks_per_row = 10
        bx = x
        by = y

        for i, block in enumerate(pool['blocks']):
            if i > 0 and i % blocks_per_row == 0:
                bx = x
                by += block_size + 5

            if block is None or not isinstance(block, dict):
                # Свободный блок
                free_info = {'next': None}
                if 'freeblock' in pool and pool['freeblock']['next']:
                    # Находим информацию о блоке в freeblock списке
                    current = pool['freeblock']['next']
                    while current:
                        if isinstance(current, dict) and current.get('address') == f"{arena['address']}_{pool['index']}_{i}":
                            free_info = current
                            break
                        current = current.get('next') if isinstance(current, dict) else None

                rect = FreeBlock(bx, by, block_size, block_size, free_info)
                self.scene.addItem(rect)
            else:
                # Занятый блок
                rect = MemoryBlock(bx, by, block_size, block_size, block)
                color = self.type_colors.get(block.get('type', 'Other'), QColor("#95A5A6"))
                rect.setBrush(QBrush(color))
                self.scene.addItem(rect)

                # Подпись типа
                if block_size > 15:
                    label = QGraphicsTextItem(block.get('type', '?')[0])
                    label.setPos(bx + 5, by + 5)
                    label.setFont(QFont("Arial", 8))
                    self.scene.addItem(label)

            bx += block_size + 5

        by += block_size + 20

        # Рисуем freeblock список
        if 'freeblock' in pool:
            current = pool['freeblock'].get('next') if isinstance(pool['freeblock'], dict) else pool['freeblock']
            items = []
            max_items = 10

            while current and len(items) < max_items:
                items.append(current)
                current = current.get('next') if isinstance(current, dict) else None

            # Отрисовка freeblock списка
            block_x = x
            block_y = by
            block_size = 30

            for i, item in enumerate(items):
                if i > 0 and i % 5 == 0:
                    block_x = x
                    block_y += block_size + 10

                rect = FreeBlock(block_x, block_y, block_size, block_size,
                               {'next': item.get('next') if isinstance(item, dict) else None})
                self.scene.addItem(rect)

                # Стрелка к следующему блоку (кроме последнего)
                if i < len(items) - 1:
                    arrow = QGraphicsLineItem(
                        block_x + block_size, block_y + block_size/2,
                        block_x + block_size + 20, block_y + block_size/2)
                    arrow.setPen(QPen(Qt.green, 2))
                    self.scene.addItem(arrow)

                block_x += block_size + 30

            if len(items) == max_items and current:
                more = QGraphicsTextItem("... more blocks ...")
                more.setPos(block_x, block_y)
                more.setFont(QFont("Arial", 7))
                self.scene.addItem(more)

        self.view.setSceneRect(0, 0, 800, by+150)

    def draw_raw_allocations(self, y):
        group = QGraphicsItemGroup()

        title = QGraphicsTextItem("Raw Allocations (>512B)")
        title.setPos(20, y)
        title.setFont(QFont("Arial", 12, QFont.Bold))
        group.addToGroup(title)
        y += 30

        # Показываем первые 10 больших объектов
        for i, alloc in enumerate(self.raw_allocations[:10]):
            size = alloc['size']
            width = min(500, max(20, size / 50))  # Масштабируем для визуализации

            rect = QGraphicsRectItem(20, y + i*30, width, 20)
            rect.setBrush(QBrush(QColor("#FF6B6B")))
            rect.setPen(QPen(Qt.black, 1))
            rect.setToolTip(f"Raw allocation\nSize: {size} B\nType: {alloc.get('type', 'unknown')}")
            group.addToGroup(rect)

            label = QGraphicsTextItem(f"{size} B")
            label.setPos(30 + width, y + i*30)
            group.addToGroup(label)

        self.scene.addItem(group)

    def draw_size_classes_stats(self, y):
        group = QGraphicsItemGroup()

        title = QGraphicsTextItem("Size Classes Distribution")
        title.setPos(20, y)
        title.setFont(QFont("Arial", 12, QFont.Bold))
        group.addToGroup(title)
        y += 30

        # Считаем статистику по классам
        class_stats = defaultdict(int)
        for arena in self.arenas:
            for pool in arena['pools']:
                class_stats[pool['size_class']] += 1

        # Рисуем гистограмму
        max_count = max(class_stats.values()) if class_stats else 1
        x_pos = 20
        for cls_idx in sorted(class_stats.keys()):
            count = class_stats[cls_idx]
            height = min(200, count * 200 / max_count)

            rect = QGraphicsRectItem(x_pos, y + 200 - height, 20, height)
            rect.setBrush(QBrush(self.get_size_class_color(cls_idx)))
            rect.setPen(QPen(Qt.black, 1))
            rect.setToolTip(f"Class {cls_idx}\nSize: {self.SIZE_CLASSES[cls_idx]} B\nPools: {count}")
            group.addToGroup(rect)

            label = QGraphicsTextItem(str(cls_idx))
            label.setPos(x_pos, y + 205)
            label.setFont(QFont("Arial", 6))
            group.addToGroup(label)

            x_pos += 25

        self.scene.addItem(group)

    def draw_debug_info(self, y):
        group = QGraphicsItemGroup()

        title = QGraphicsTextItem("Debug Information")
        title.setPos(20, y)
        title.setFont(QFont("Arial", 12, QFont.Bold))
        group.addToGroup(title)
        y += 30

        # Показываем последние 5 отладочных сообщений
        for i, msg in enumerate(self.debug_info[-5:]):
            text = QGraphicsTextItem(msg)
            text.setPos(20, y + i*20)
            text.setFont(QFont("Arial", 8))
            group.addToGroup(text)

        self.scene.addItem(group)

    def get_size_class_color(self, cls_idx):
        """Возвращает цвет для класса размеров"""
        hue = (cls_idx * 30) % 360
        return QColor.fromHsv(hue, 150, 200)

    # Методы управления объектами
    def create_object(self, func, type_name):
        try:
            obj = func()
            size = asizeof.asizeof(obj)

            # Для больших объектов (>512B) добавляем в raw_allocations
            if size > 512:
                alloc_info = self.raw_alloc(size)
                if alloc_info is None:
                    raise Exception("Failed to allocate raw memory")
                self.raw_allocations.append({
                    'obj': obj,
                    'type': type_name,
                    'size': size,
                    'address': alloc_info['address'],
                    'alloc_info': alloc_info
                })
            else:
                alloc_info = self.pymalloc_alloc(size)
                if alloc_info is None:
                    raise Exception("Failed to allocate memory via pymalloc")

                # Добавляем информацию о типе в блок
                alloc_info['type'] = type_name
                alloc_info['value'] = str(obj)[:100]

                # Обновляем информацию в пуле
                pool = alloc_info.get('pool')
                if pool and isinstance(pool, dict):
                    block_idx = alloc_info.get('index')
                    if block_idx is not None and block_idx < len(pool['blocks']):
                        pool['blocks'][block_idx] = alloc_info  # Обновляем блок в пуле

                self.objects.append({
                    'obj': obj,
                    'type': type_name,
                    'size': size,
                    'alloc_info': alloc_info
                })

            self.update_memory_info()
            self.repaint_heap()

        except Exception as e:
            QMessageBox.warning(self, "Error", f"Failed to create object: {str(e)}")

    def delete_object(self):
        selected = self.list_w.selectedItems()
        if not selected:
            QMessageBox.information(self, "Info", "No objects selected")
            return
        for item in reversed(selected):
            idx = self.list_w.row(item)
            if 0 <= idx < len(self.objects):
                d = self.objects[idx]
                self.pymalloc_free(d['alloc_info'])     # освобождение памяти
                del self.objects[idx]

        # raw-объекты уже содержат 'alloc_info'
        self.raw_allocations = [a for a in self.raw_allocations
                                if a['obj'] not in [d['obj'] for d in self.objects]]

        gc.collect()
        self.update_memory_info()
        self.repaint_heap()

    def clear_all(self):
        # Освобождаем всю память
        for obj in self.objects:
            if 'alloc_info' in obj:
                self.pymalloc_free(obj['alloc_info'])

        for alloc in self.raw_allocations:
            self.raw_free(alloc['alloc_info'])

        self.objects.clear()
        self.raw_allocations.clear()
        gc.collect()
        self.update_memory_info()
        self.repaint_heap()

    def modify_object(self):
        selected = self.list_w.selectedItems()
        if not selected or len(selected) > 1:
            QMessageBox.information(self, "Info", "Please select exactly one object")
            return

        idx = self.list_w.row(selected[0])
        if idx < 0 or idx >= len(self.objects):
            return

        obj_info = self.objects[idx]
        obj = obj_info['obj']
        type_name = obj_info['type']

        if type_name == "Dict":
            self.modify_dict(obj)
        elif type_name == "List":
            self.modify_list(obj)
        elif type_name == "Set":
            self.modify_set(obj)
        elif type_name == "Bytearray":
            self.modify_bytearray(obj)
        else:
            QMessageBox.information(self, "Info", f"Cannot modify {type_name} objects")
            return

        # Обновляем информацию об объекте
        obj_info['size'] = asizeof.asizeof(obj)
        obj_info['value'] = str(obj)[:100]
        self.update_memory_info()

    def modify_dict(self, obj):
        key, ok = QInputDialog.getText(self, "Modify Dictionary", "Enter key:")
        if not ok:
            return

        value, ok = QInputDialog.getText(self, "Modify Dictionary", "Enter value (Python expression):")
        if not ok:
            return

        try:
            value = ast.literal_eval(value)
        except:
            pass  # Оставляем как строку, если не удалось вычислить

        obj[key] = value

    def modify_list(self, obj):
        action, ok = QInputDialog.getItem(self, "Modify List", "Action:",
                                         ["Append", "Insert", "Remove"], 0, False)
        if not ok:
            return

        if action == "Append":
            value, ok = QInputDialog.getText(self, "Append to List", "Enter value:")
            if ok:
                try:
                    value = ast.literal_eval(value)
                except:
                    pass
                obj.append(value)
        elif action == "Insert":
            index, ok = QInputDialog.getInt(self, "Insert into List", "Index:", 0, 0, len(obj))
            if ok:
                value, ok = QInputDialog.getText(self, "Insert into List", "Enter value:")
                if ok:
                    try:
                        value = ast.literal_eval(value)
                    except:
                        pass
                    obj.insert(index, value)
        elif action == "Remove":
            value, ok = QInputDialog.getText(self, "Remove from List", "Enter value:")
            if ok:
                try:
                    value = ast.literal_eval(value)
                except:
                    pass
                if value in obj:
                    obj.remove(value)

    def modify_set(self, obj):
        action, ok = QInputDialog.getItem(self, "Modify Set", "Action:",
                                         ["Add", "Remove"], 0, False)
        if not ok:
            return

        value, ok = QInputDialog.getText(self, "Modify Set", "Enter value:")
        if ok:
            try:
                value = ast.literal_eval(value)
            except:
                pass

            if action == "Add":
                obj.add(value)
            elif action == "Remove" and value in obj:
                obj.remove(value)

    def modify_bytearray(self, obj):
        value, ok = QInputDialog.getText(self, "Modify Bytearray", "Enter byte (0-255):")
        if ok:
            try:
                b = int(value)
                if 0 <= b <= 255:
                    obj.append(b)
            except ValueError:
                QMessageBox.warning(self, "Error", "Invalid byte value")

    def navigate_back(self):
        if self.view.view_mode == "arenas":
            return

        if self.view.view_mode == "pool":
            self.view.view_mode = "arena"
            self.view.selected_pool = None
        elif self.view.view_mode == "arena":
            self.view.view_mode = "arenas"
            self.view.selected_arena = None

        self.repaint_heap()
        self.update_back_button_state()

    def update_back_button_state(self):
        self.back_btn.setEnabled(self.view.view_mode != "arenas")

    def reset_view(self):
        self.view.view_mode = "arenas"
        self.view.selected_arena = None
        self.view.selected_pool = None
        self.view.resetTransform()
        self.repaint_heap()
        self.update_back_button_state()

    def show_tracemalloc(self):
        snapshot = tracemalloc.take_snapshot()
        top_stats = snapshot.statistics('traceback')

        dialog = QDialog(self)
        dialog.setWindowTitle("Memory Allocation Traces")
        dialog.setMinimumSize(800, 600)

        layout = QVBoxLayout()

        # Фильтр для показа только наших файлов
        filter_edit = QLineEdit()
        filter_edit.setPlaceholderText("Filter by filename...")
        layout.addWidget(filter_edit)

        table = QTableWidget()
        table.setColumnCount(4)
        table.setHorizontalHeaderLabels(["Size (KB)", "Count", "File", "Line"])
        table.setSortingEnabled(True)

        stats = []
        for stat in top_stats:
            for frame in stat.traceback:
                if "memory_monitor.py" in str(frame):
                    stats.append(stat)
                    break

        table.setRowCount(len(stats))
        for row, stat in enumerate(stats):
            size_item = QTableWidgetItem(f"{stat.size/1024:.2f}")
            count_item = QTableWidgetItem(str(stat.count))

            # Берем первый фрейм из трассировки
            frame = stat.traceback[0]
            file_item = QTableWidgetItem(str(frame.filename))
            line_item = QTableWidgetItem(str(frame.lineno))

            table.setItem(row, 0, size_item)
            table.setItem(row, 1, count_item)
            table.setItem(row, 2, file_item)
            table.setItem(row, 3, line_item)

        table.resizeColumnsToContents()

        # Фильтрация по вводу
        def apply_filter():
            filter_text = filter_edit.text().lower()
            for row in range(table.rowCount()):
                file_text = table.item(row, 2).text().lower()
                table.setRowHidden(row, filter_text not in file_text)

        filter_edit.textChanged.connect(apply_filter)

        layout.addWidget(table)
        dialog.setLayout(layout)
        dialog.exec_()

    def show_ref_counts(self):
        dialog = QDialog(self)
        dialog.setWindowTitle("Reference Counts Information")
        dialog.setMinimumSize(600, 400)

        layout = QVBoxLayout()
        text = QTextEdit()
        text.setReadOnly(True)

        ref_info = "Reference Counts Basics:\n\n"
        ref_info += "Every Python object has a reference count (ob_refcnt)\n"
        ref_info += "When it reaches 0, the object is freed\n\n"
        ref_info += "Operations that affect refcount:\n"
        ref_info += "  - Assignment: increases refcount\n"
        ref_info += "  - Deleting variable: decreases refcount\n"
        ref_info += "  - Passing to function: increases refcount\n"
        ref_info += "  - Returning from function: may decrease refcount\n\n"

        if self.objects:
            ref_info += "Current objects reference examples:\n"
            for obj, type_name, _ in self.objects[:5]:  # Покажем первые 5 объектов
                ref_info += f"  {type_name}: {sys.getrefcount(obj) - 1} references\n"

        text.setPlainText(ref_info)
        layout.addWidget(text)

        close_btn = QPushButton("Close")
        close_btn.clicked.connect(dialog.close)
        layout.addWidget(close_btn)

        dialog.setLayout(layout)
        dialog.exec_()

    def show_reference_chain(self):
        selected = self.list_w.selectedItems()
        if not selected or len(selected) > 1:
            QMessageBox.information(self, "Info", "Please select exactly one object")
            return

        idx = self.list_w.row(selected[0])
        if idx < 0 or idx >= len(self.objects):
            return

        obj = self.objects[idx][0]

        dialog = QDialog(self)
        dialog.setWindowTitle("Reference Chain")
        dialog.setMinimumSize(600, 400)

        layout = QVBoxLayout()
        text = QTextEdit()
        text.setReadOnly(True)

        # Простой анализ ссылок
        ref_chain = f"Reference chain for {type(obj).__name__} object:\n\n"
        ref_chain += f"1. Current reference count: {sys.getrefcount(obj) - 1}\n\n"

        # Пытаемся найти, кто ссылается на этот объект
        referrers = gc.get_referrers(obj)
        ref_chain += f"2. Referenced by {len(referrers)} objects:\n"

        for i, referrer in enumerate(referrers[:10]):  # Покажем первые 10
            ref_chain += f"  {i+1}. {str(referrer)[:100]}\n"

        text.setPlainText(ref_chain)
        layout.addWidget(text)

        close_btn = QPushButton("Close")
        close_btn.clicked.connect(dialog.close)
        layout.addWidget(close_btn)

        dialog.setLayout(layout)
        dialog.exec_()

    def get_gc_info(self):
        gc.collect()
        return {
            'enabled': gc.isenabled(),
            'threshold': gc.get_threshold(),
            'count': gc.get_count(),
            'objects': len(gc.get_objects()),
            'garbage': len(gc.garbage)
        }

    def update_back_button_state(self):
        self.back_btn.setEnabled(self.view.view_mode != "arenas")

    def debug_memory(self):
        """Отображает отладочную информацию о памяти"""
        dialog = QDialog(self)
        dialog.setWindowTitle("Memory Debug Information")
        dialog.setMinimumSize(600, 400)

        layout = QVBoxLayout()

        text = QTextEdit()
        text.setReadOnly(True)

        # Собираем отладочную информацию
        debug_info = []

        # Информация о аренах
        debug_info.append("=== Arenas ===")
        for i, arena in enumerate(self.arenas):
            debug_info.append(
                f"Arena {i}: {hex(arena['address'])} "
                f"Pools: {arena['ntotalpools']} total, {arena['nfreepools']} free"
            )

        # Информация о usedpools
        debug_info.append("\n=== Usedpools ===")
        for i, pool_list in enumerate(self.usedpools):
            count = 0
            pool = pool_list['next']
            while pool:
                count += 1
                pool = pool['next']
            if count > 0:
                debug_info.append(f"Class {i}: {count} pools")

        # Информация о freepools
        debug_info.append(f"\nFreepools: {len(self.freepools)}")

        # Информация об объектах
        debug_info.append("\n=== Objects ===")
        debug_info.append(f"Total objects: {len(self.objects)}")
        debug_info.append(f"Raw allocations: {len(self.raw_allocations)}")

        # Логи отладки
        if DEBUG_MODE:
            debug_info.append("\n=== Debug Log ===")
            debug_info.extend(self.debug_info[-10:])

        text.setPlainText("\n".join(debug_info))
        layout.addWidget(text)

        close_btn = QPushButton("Close")
        close_btn.clicked.connect(dialog.close)
        layout.addWidget(close_btn)

        dialog.setLayout(layout)
        dialog.exec_()

    def show_gc_stats(self):
        """Показывает статистику сборщика мусора"""
        dialog = QDialog(self)
        dialog.setWindowTitle("Garbage Collector Statistics")
        dialog.setMinimumSize(500, 300)

        layout = QVBoxLayout()

        text = QTextEdit()
        text.setReadOnly(True)

        # Собираем статистику GC
        gc.collect()
        stats = [
            f"GC enabled: {gc.isenabled()}",
            f"Thresholds: {gc.get_threshold()}",
            f"Counts: {gc.get_count()}",
            f"Tracked objects: {len(gc.get_objects())}",
            f"Garbage: {len(gc.garbage)}"
        ]

        # Показываем объекты с циклическими ссылками
        garbage = []
        for obj in gc.garbage:
            garbage.append(f"{type(obj).__name__}: {repr(obj)[:100]}")

        if garbage:
            stats.append("\nObjects with cyclic references:")
            stats.extend(garbage[:10])  # Показываем первые 10

        text.setPlainText("\n".join(stats))
        layout.addWidget(text)

        close_btn = QPushButton("Close")
        close_btn.clicked.connect(dialog.close)
        layout.addWidget(close_btn)

        dialog.setLayout(layout)
        dialog.exec_()

class ObjectDetailsWindow(QDialog):
    def __init__(self, obj_info, parent=None):
        super().__init__(parent)
        self.setWindowTitle("Object Details")
        self.setMinimumSize(500, 400)
        self.obj_info = obj_info

        layout = QVBoxLayout()

        # Основная информация
        info_group = QGroupBox("Object Information")
        info_layout = QFormLayout()

        info_layout.addRow("Type:", QLabel(obj_info.get('type', 'Unknown')))
        info_layout.addRow("Size:", QLabel(f"{obj_info.get('size', 0)} bytes"))

        if 'class' in obj_info:
            info_layout.addRow("Size class:", QLabel(str(obj_info['class'])))

        if 'address' in obj_info:
            info_layout.addRow("Address:", QLabel(hex(obj_info['address'])))

        if 'arena' in obj_info and obj_info['arena']:
            info_layout.addRow("Arena:", QLabel(hex(obj_info['arena']['address'])))

        if 'pool' in obj_info and obj_info['pool']:
            info_layout.addRow("Pool:", QLabel(str(obj_info['pool']['index'])))
            info_layout.addRow("Pool state:", QLabel(obj_info['pool'].get('state', 'unknown')))

        info_group.setLayout(info_layout)
        layout.addWidget(info_group)

        # Детали содержимого
        if 'value' in obj_info:
            content_group = QGroupBox("Content")
            content_layout = QVBoxLayout()

            text = QTextEdit()
            text.setPlainText(str(obj_info['value']))
            text.setReadOnly(True)
            content_layout.addWidget(text)

            content_group.setLayout(content_layout)
            layout.addWidget(content_group)

        # Кнопка закрытия
        close_btn = QPushButton("Close")
        close_btn.clicked.connect(self.close)
        layout.addWidget(close_btn)

        self.setLayout(layout)

if __name__ == "__main__":
    app = QApplication(sys.argv)
    app.setStyle("Fusion")

    palette = QPalette()
    palette.setColor(QPalette.Window, QColor(240, 240, 240))
    palette.setColor(QPalette.WindowText, Qt.black)
    palette.setColor(QPalette.Base, Qt.white)
    palette.setColor(QPalette.AlternateBase, QColor(240, 240, 240))
    palette.setColor(QPalette.ToolTipBase, Qt.white)
    palette.setColor(QPalette.ToolTipText, Qt.black)
    palette.setColor(QPalette.Text, Qt.black)
    palette.setColor(QPalette.Button, QColor(240, 240, 240))
    palette.setColor(QPalette.ButtonText, Qt.black)
    palette.setColor(QPalette.BrightText, Qt.red)
    palette.setColor(QPalette.Highlight, QColor(61, 174, 233))
    palette.setColor(QPalette.HighlightedText, Qt.white)
    app.setPalette(palette)

    win = MemoryMonitorApp()
    win.show()
    sys.exit(app.exec_())
