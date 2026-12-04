import re
import unicodedata
from datetime import datetime, date
from flask_login import UserMixin
from werkzeug.security import generate_password_hash, check_password_hash
from app.extensions import db

class User(UserMixin, db.Model):
    __tablename__ = 'users'
    
    id = db.Column(db.Integer, primary_key=True)
    username = db.Column(db.String(50), unique=True, nullable=False)
    password_hash = db.Column(db.String(255), nullable=False)
    full_name = db.Column(db.String(100), nullable=False)
    role = db.Column(db.String(20), nullable=False, default='staff')  # 'manager' or 'staff'
    telegram_chat_id = db.Column(db.String(50), nullable=True)
    email = db.Column(db.String(100), nullable=True)
    is_active = db.Column(db.Boolean, default=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    
    # Relationships
    assigned_lots = db.relationship('Lot', backref='assignee', foreign_keys='Lot.assigned_to', lazy='dynamic')
    assigned_tasks = db.relationship('CostEntryTask', backref='assignee', foreign_keys='CostEntryTask.assigned_to', lazy='dynamic')
    
    def set_password(self, password):
        self.password_hash = generate_password_hash(password)
        
    def check_password(self, password):
        return check_password_hash(self.password_hash, password)
    
    @property
    def is_admin(self):
        return self.role == 'admin'

    @property
    def is_manager(self):
        return self.role in ('manager', 'admin')

    @property
    def is_staff(self):
        return self.role == 'staff'
    
    def to_dict(self):
        return {
            'id': self.id,
            'username': self.username,
            'full_name': self.full_name,
            'role': self.role,
            'telegram_chat_id': self.telegram_chat_id,
            'email': self.email,
            'is_active': self.is_active
        }

class Customer(db.Model):
    __tablename__ = 'customers'
    
    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(200), unique=True, nullable=False)
    code = db.Column(db.String(50), nullable=True)
    contact_person = db.Column(db.String(100), nullable=True)
    phone = db.Column(db.String(50), nullable=True)
    email = db.Column(db.String(100), nullable=True)
    address = db.Column(db.Text, nullable=True)
    tax_code = db.Column(db.String(50), nullable=True)
    notes = db.Column(db.Text, nullable=True)
    is_active = db.Column(db.Boolean, default=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    
    lots = db.relationship('Lot', backref='customer', lazy='dynamic')

    @property
    def sales_lots(self):
        """Chỉ các lô bán hàng thực tế (source_type != 'cpvh')"""
        return [l for l in self.lots.all() if not l.is_deleted and l.is_sales_lot]

    @property
    def unresolved_cpvh_lots(self):
        """Các nhóm CPVH chưa đối soát gắn với khách hàng này (nếu có)"""
        return [l for l in self.lots.all() if not l.is_deleted and l.is_unresolved_cpvh]

    @property
    def active_lots(self):
        """Chỉ Sales Lot mới được tính vào KPI số lô và tổng hợp tài chính khách hàng"""
        return self.sales_lots

    @property
    def total_lots(self):
        return len(self.active_lots)

    @property
    def total_revenue(self):
        return sum(l.total_sell_revenue for l in self.active_lots)

    @property
    def total_cost(self):
        return sum((l.total_buy_cost + l.total_operating_cost) for l in self.active_lots)

    @property
    def net_profit(self):
        return sum(l.net_profit for l in self.active_lots)

    @property
    def margin_percent(self):
        rev = self.total_revenue
        if rev > 0:
            return round((self.net_profit / rev) * 100.0, 2)
        return 0.0

    @property
    def latest_lot(self):
        lots = self.active_lots
        if not lots:
            return None
        return sorted(lots, key=lambda l: (l.year or 0, l.month or 0, l.id), reverse=True)[0]

    def to_dict(self):
        return {
            'id': self.id,
            'name': self.name,
            'code': self.code or '',
            'contact_person': self.contact_person or '',
            'phone': self.phone or '',
            'email': self.email or '',
            'total_lots': self.total_lots,
            'total_revenue': self.total_revenue,
            'net_profit': self.net_profit,
            'margin_percent': self.margin_percent
        }

class Supplier(db.Model):
    __tablename__ = 'suppliers'
    
    id = db.Column(db.Integer, primary_key=True)
    tax_code = db.Column(db.String(50), nullable=True, index=True)
    supplier_code = db.Column(db.String(50), nullable=True)
    name = db.Column(db.String(300), nullable=False)
    address = db.Column(db.Text, nullable=True)
    
    def to_dict(self):
        return {
            'id': self.id,
            'tax_code': self.tax_code or '',
            'supplier_code': self.supplier_code or '',
            'name': self.name,
            'address': self.address or ''
        }

class Target(db.Model):
    __tablename__ = 'targets'
    
    id = db.Column(db.Integer, primary_key=True)
    year = db.Column(db.Integer, nullable=False)
    month = db.Column(db.Integer, nullable=False)
    target_amount = db.Column(db.Float, nullable=False)  # Đơn vị: nghìn đồng
    
    __table_args__ = (db.UniqueConstraint('year', 'month', name='uq_target_year_month'),)
    
    @property
    def target_amount_vnd(self):
        # 1 nghìn đồng = 1,000 VND
        return (self.target_amount or 0) * 1000

STANDARD_VEHICLE_SLOTS = {
    1: {'category': 'Vận chuyển', 'default_name': 'Cước vận chuyển'},
    2: {'category': 'Bốc xếp', 'default_name': 'Chi phí dịch vụ bốc xếp'},
    3: {'category': 'Kiểm định', 'default_name': 'Dịch vụ Quatest'},
    4: {'category': 'Cửa khẩu', 'default_name': 'Phí cửa khẩu'},
    5: {'category': 'Tờ khai', 'default_name': 'Dịch vụ tờ khai Hải quan'},
    6: {'category': 'Cửa khẩu', 'default_name': 'Phí Cơ sở hạ tầng'},
    7: {'category': 'Cửa khẩu', 'default_name': 'Vé xe'},
    8: {'category': 'Phụ phí', 'default_name': 'Chi phí lưu kho HTT'},
}

def classify_standard_vehicle_slot(item_or_desc, fallback_cat=None):
    """
    Xác định thứ tự vị trí chuẩn hóa (Slot 1 -> 8) cho 8 hạng mục bắt buộc của từng xe:
    1. Vận chuyển: Cước vận chuyển
    2. Bốc xếp: Chi phí dịch vụ bốc xếp
    3. Kiểm định: Dịch vụ Quatest
    4. Cửa khẩu: Phí cửa khẩu
    5. Tờ khai: Dịch vụ tờ khai Hải quan
    6. Cửa khẩu: Phí Cơ sở hạ tầng
    7. Cửa khẩu: Vé xe
    8. Phụ phí: Chi phí lưu kho HTT (1 cont TQ = 2 cont VN) / Chi phí lưu kho HTT
    9+: Các chi phí phụ trợ khác phát sinh thêm
    """
    if hasattr(item_or_desc, 'service_description'):
        raw_desc = item_or_desc.service_description or ''
        raw_cat = getattr(item_or_desc, 'category', '') or ''
    elif hasattr(item_or_desc, 'description'):
        raw_desc = item_or_desc.description or ''
        raw_cat = getattr(item_or_desc, 'category', '') or ''
    else:
        raw_desc = str(item_or_desc or '')
        raw_cat = str(fallback_cat or '')

    combined = f"{raw_desc} {raw_cat}".lower()
    combined_nfc = unicodedata.normalize('NFC', combined)
    combined_ascii = ''.join(c for c in unicodedata.normalize('NFD', combined) if unicodedata.category(c) != 'Mn')

    # Slot 6: Phí Cơ sở hạ tầng (ưu tiên lọc trước Cửa khẩu chung)
    if any(k in combined_nfc for k in ['cơ sở hạ tầng', 'csht', 'hạ tầng']) or \
       any(k in combined_ascii for k in ['co so ha tang', 'csht', 'ha tang']):
        return 6

    # Slot 7: Vé xe (ưu tiên lọc trước Cửa khẩu chung)
    if any(k in combined_nfc for k in ['vé xe', 've xe', 'vé cổng', 'cổng b1']) or \
       any(k in combined_ascii for k in ['ve xe', 've cong', 'cong b1']):
        return 7

    # Slot 8: Phụ phí / Lưu kho
    if any(k in combined_nfc for k in ['lưu kho', 'kho htt', 'htt', 'lưu ca', 'phụ phí']) or \
       any(k in combined_ascii for k in ['luu kho', 'kho htt', 'htt', 'luu ca', 'phu phi']):
        return 8

    # Slot 3: Kiểm định / Quatest / Giám định
    if any(k in combined_nfc for k in ['quatest', 'kiểm định', 'giám định', 'giám đinh', 'lấy mẫu', 'kiểm dịch', 'kiểm tra chất lượng']) or \
       any(k in combined_ascii for k in ['quatest', 'kiem dinh', 'giam dinh', 'lay mau', 'kiem dich', 'kiem tra chat luong']) or \
       raw_cat == 'Kiểm định':
        return 3

    # Slot 2: Bốc xếp
    if any(k in combined_nfc for k in ['bốc xếp', 'bốp xếp', 'boc xep', 'sang tải', 'nâng hạ', 'sang hàng', 'bốc dỡ']) or \
       any(k in combined_ascii for k in ['boc xep', 'bop xep', 'sang tai', 'nang ha', 'sang hang', 'boc do']) or \
       raw_cat == 'Bốc xếp':
        return 2

    # Slot 5: Tờ khai / Hải quan
    if any(k in combined_nfc for k in ['tờ khai', 'to khai', 'dvtk', 'dvtkhq', 'hải quan', 'thông quan']) or \
       any(k in combined_ascii for k in ['to khai', 'dvtk', 'dvtkhq', 'hai quan', 'thong quan']) or \
       raw_cat == 'Tờ khai':
        return 5

    # Slot 4: Phí cửa khẩu (sau khi đã tách riêng CSHT và Vé xe)
    if any(k in combined_nfc for k in ['cửa khẩu', 'cưa khẩu', 'phí cửa khẩu']) or \
       any(k in combined_ascii for k in ['cua khau', 'phi cua khau']) or \
       raw_cat == 'Cửa khẩu':
        return 4

    # Slot 1: Vận chuyển / Cước
    if any(k in combined_nfc for k in ['vận chuyển', 'cước']) or \
       any(k in combined_ascii for k in ['van chuyen', 'cuoc']) or \
       raw_cat == 'Vận chuyển':
        return 1

    return 9

def _item_matches_vehicle(item, plate, label):
    """Kiểm tra xem một RevenueItem hoặc OperatingCost có thuộc về xe được chỉ định hay không."""
    plate_lower = (plate or '').lower().strip()
    label_lower = (label or '').lower().strip()
    norm_plate = re.sub(r'[^a-zA-Z0-9]', '', plate_lower)
    m_cont_label = re.search(r'cont\s*\(?(\d+)\)?', label_lower)
    m_t_label = re.search(r'(\d+)\s*t\b', label_lower)

    if hasattr(item, 'service_description'):
        # RevenueItem
        p_vn = (item.vehicle_plate_vn or '').strip().lower()
        desc = (item.service_description or '').strip().lower()
        weight = (item.weight_class or '').strip().lower()
        norm_p_vn = re.sub(r'[^a-zA-Z0-9]', '', p_vn)
        if norm_p_vn:
            return norm_p_vn == norm_plate
        m_cont_item = re.search(r'cont\s*\(?(\d+)\)?', f"{desc} {weight}")
        m_t_item = re.search(r'(?<![,\.\d])(\d+)\s*t\b', f"{desc} {weight}")
        if m_cont_label and m_cont_item and m_cont_label.group(1) == m_cont_item.group(1):
            return True
        if m_t_label and m_t_item and m_t_label.group(1) == m_t_item.group(1):
            return True
        if norm_plate and norm_plate in re.sub(r'[^a-zA-Z0-9]', '', desc):
            return True
        return False
    else:
        # OperatingCost
        c_plate = (item.vehicle_plate or '').strip().lower()
        c_desc = (item.description or '').strip().lower()
        norm_c_plate = re.sub(r'[^a-zA-Z0-9]', '', c_plate)
        if norm_c_plate:
            return norm_c_plate == norm_plate
        m_cont_cost = re.search(r'cont\s*\(?(\d+)\)?', c_desc)
        m_t_cost = re.search(r'(?<![,\.\d])(\d+)\s*t\b', c_desc)
        if m_cont_label and m_cont_cost and m_cont_label.group(1) == m_cont_cost.group(1):
            return True
        if m_t_label and m_t_cost and m_t_label.group(1) == m_t_cost.group(1):
            return True
        if norm_plate and norm_plate in re.sub(r'[^a-zA-Z0-9]', '', c_desc):
            return True
        return False

class Lot(db.Model):
    __tablename__ = 'lots'
    
    id = db.Column(db.Integer, primary_key=True)
    lot_label = db.Column(db.String(50), nullable=True)  # 'Lô 1', 'Lô 2', hoặc mã tự sinh
    customer_id = db.Column(db.Integer, db.ForeignKey('customers.id'), nullable=True, index=True)
    company = db.Column(db.String(200), nullable=True)   # Johnson 2, Sunluxe, Keep Rise...
    customs_declaration = db.Column(db.String(150), nullable=True, index=True)  # Số tờ khai HQ
    month = db.Column(db.Integer, nullable=False, index=True)
    year = db.Column(db.Integer, nullable=False, index=True)
    start_date = db.Column(db.Date, nullable=True)
    end_date = db.Column(db.Date, nullable=True)
    
    source_sheet = db.Column(db.String(50), nullable=True)
    source_type = db.Column(db.String(20), default='gido')  # 'gido' hoặc 'ghnlog'
    
    # Workflow
    status = db.Column(db.String(20), default='pending', index=True)  # 'pending', 'assigned', 'in_progress', 'completed'
    assigned_to = db.Column(db.Integer, db.ForeignKey('users.id'), nullable=True, index=True)
    cost_deadline = db.Column(db.Date, nullable=True)
    created_by = db.Column(db.Integer, db.ForeignKey('users.id'), nullable=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    completed_at = db.Column(db.DateTime, nullable=True)
    is_deleted = db.Column(db.Boolean, default=False, index=True)
    deleted_at = db.Column(db.DateTime, nullable=True)
    deleted_by = db.Column(db.Integer, db.ForeignKey('users.id'), nullable=True)
    
    # Relationships
    revenue_items = db.relationship('RevenueItem', backref='lot', cascade='all, delete-orphan', lazy='selectin')
    operating_costs = db.relationship('OperatingCost', backref='lot', cascade='all, delete-orphan', lazy='selectin')
    tasks = db.relationship('CostEntryTask', backref='lot', cascade='all, delete-orphan', lazy='dynamic')
    
    @property
    def root_operating_costs(self):
        """Danh sách các khoản chi phí vận hành cấp gốc (không tính các khoản con để tránh trùng lặp)"""
        return [
            cost for cost in self.operating_costs
            if not cost.is_deleted and not cost.parent_cost_id and not cost.parent_revenue_item_id
        ]

    @property
    def total_sell_revenue(self):
        """Tổng doanh thu bán (chưa VAT) của lô"""
        revenue_items_total = sum(item.effective_total_sell_price for item in self.active_revenue_items)
        operating_costs_sell = sum(
            cost.effective_sell_price for cost in self.root_operating_costs
        )
        return revenue_items_total + operating_costs_sell
    
    def get_recognized_revenue(self, month, year):
        """Doanh thu của lô này được ghi nhận trong một kỳ tháng/năm cụ thể theo kỳ xuất HĐ"""
        ri_rev = sum(
            item.effective_total_sell_price for item in self.active_revenue_items
            if item.effective_revenue_month == month and item.effective_revenue_year == year
        )
        ops_rev = sum(
            cost.effective_sell_price for cost in self.root_operating_costs
            if cost.effective_revenue_month == month and cost.effective_revenue_year == year
        )
        return ri_rev + ops_rev

    @property
    def has_deferred_revenue(self):
        """Kiểm tra xem trong lô có khoản doanh thu nào bị lệch kỳ xuất HĐ hay không"""
        return any(item.is_deferred_revenue for item in self.active_revenue_items) or \
               any(cost.is_deferred_revenue for cost in self.active_operating_costs)
    
    @property
    def total_buy_cost(self):
        """Tổng chi phí mua (đã có VAT) từ báo cáo bán hàng"""
        return sum(item.effective_total_buy_price for item in self.active_revenue_items)
    
    @property
    def total_operating_cost(self):
        """Tổng chi phí vận hành thực tế (chỉ tính khoản gốc, tự cộng từ các khoản con nếu có)"""
        return sum(cost.effective_total_amount for cost in self.root_operating_costs)
    
    @property
    def gross_profit(self):
        """Lợi nhuận gộp (Doanh thu bán - Giá mua hàng)"""
        return self.total_sell_revenue - self.total_buy_cost
    
    @property
    def net_profit(self):
        """Lợi nhuận thực tế (Doanh thu bán - Giá mua - Chi phí vận hành)"""
        return self.total_sell_revenue - self.total_buy_cost - self.total_operating_cost
    
    @property
    def profit_margin(self):
        rev = self.total_sell_revenue
        if rev > 0:
            return round((self.net_profit / rev) * 100, 2)
        return 0.0

    @property
    def is_sales_lot(self):
        """Phân biệt lô bán hàng thực tế với các nhóm CPVH chưa đối soát"""
        return self.source_type != 'cpvh'

    @property
    def is_unresolved_cpvh(self):
        """Nhóm chi phí vận hành chưa đối soát chắc chắn với Sales Lot nào"""
        return self.source_type == 'cpvh'

    @property
    def display_lot_label(self):
        """Tên nhãn hiển thị: Sales Lot giữ nguyên mã lô, nhóm CPVH thể hiện rõ bản chất"""
        if self.is_unresolved_cpvh:
            lbl = self.lot_label or f"Nhóm CPVH #{self.id}"
            if lbl.lower().startswith('lô cp'):
                return lbl.replace('Lô CP', 'Nhóm CPVH').replace('lô cp', 'Nhóm CPVH')
            return lbl
        return self.lot_label or f"Lô #{self.id}"

    @classmethod
    def sales_lots_query(cls):
        """Query scope: Chỉ các Sales Lot active (không bao gồm nhóm CPVH chưa đối soát)"""
        return cls.query.filter(cls.is_deleted == False, cls.source_type != 'cpvh')

    @classmethod
    def unresolved_cpvh_query(cls):
        """Query scope: Chỉ các nhóm CPVH chưa đối soát active"""
        return cls.query.filter(cls.is_deleted == False, cls.source_type == 'cpvh')

    @property
    def display_customer_name(self):
        """Tên khách hàng chuẩn hóa hiển thị trên bảng lô hàng"""
        if self.customer and self.customer.name:
            return self.customer.name
        if self.company:
            return self.company
        return "Khách vãng lai"

    @property
    def display_contact_person(self):
        """Người liên hệ nếu có"""
        if self.customer and self.customer.contact_person:
            return self.customer.contact_person
        if self.company and ('mr ' in self.company.lower() or 'anh ' in self.company.lower()):
            parts = self.company.split('_')
            if len(parts) > 1:
                return parts[0].strip()
        return None

    @property
    def active_revenue_items(self):
        items = [item for item in self.revenue_items if not item.is_deleted]
        return sorted(items, key=lambda x: x.id)

    @property
    def active_operating_costs(self):
        return [cost for cost in self.operating_costs if not cost.is_deleted]

    @property
    def cost_status(self):
        """
        Trạng thái điền chi phí vận hành:
        - 'none': Chưa có chi phí
        - 'partial': Có chi phí nhưng chưa đủ thông tin hợp lệ
        - 'completed': Đã đủ thông tin hợp lệ và hoàn tất
        """
        costs = [cost for cost in self.operating_costs if not cost.is_deleted and not cost.is_parent]
        if not costs or len(costs) == 0:
            return 'none'
        all_valid = True
        for c in costs:
            has_desc = bool(c.description and c.description.strip())
            has_amount = bool((c.total_amount and c.total_amount > 0) or (c.cost_amount and c.cost_amount > 0))
            has_doc = bool(c.invoice_type or c.invoice_number or (c.note and 'không hđ' in c.note.lower()))
            has_supp = bool(c.supplier_name or c.supplier_tax_code)
            if not (has_desc and has_amount and has_doc and has_supp and c.document_date):
                all_valid = False
                break
        if all_valid and self.status == 'completed':
            return 'completed'
        return 'partial'

    @property
    def is_cost_complete(self):
        return self.cost_status == 'completed'

    @property
    def distinct_vehicles(self):
        """
        Danh sách tất cả các xe / biển số xe (BKS) vận hành trong lô hàng này.
        Thu thập từ cả doanh thu bán hàng (RevenueItem) và chi phí vận hành (OperatingCost).
        """
        vehicles = []
        seen = set()

        def _add(plate, label=None):
            if not plate:
                return
            cleaned = str(plate).strip()
            if not cleaned or cleaned.lower() in ('none', '-', 'nan', 'null', ''):
                return
            cleaned = re.sub(r'\s+', ' ', cleaned).strip()
            key = re.sub(r'[^a-zA-Z0-9]', '', cleaned).lower()
            if key and key not in seen:
                seen.add(key)
                vehicles.append({
                    'plate': cleaned,
                    'label': label or cleaned
                })

        # Thu thập các biển số xe Trung Quốc trung chuyển chở hàng TQ -> VN sang xe cho phương tiện VN trong lô
        transit_plates = set()
        for ri in self.active_revenue_items:
            p_vn = (ri.vehicle_plate_vn or '').strip()
            p_cn = (ri.vehicle_plate_cn or '').strip()
            if p_vn and p_cn:
                for sub in re.split(r'[\s,\n/]+', p_cn):
                    sub_clean = sub.strip().lower()
                    if sub_clean and len(sub_clean) >= 3:
                        transit_plates.add(sub_clean)

        # Pass 1: explicit plates from revenue items
        for ri in self.active_revenue_items:
            p_vn = (ri.vehicle_plate_vn or '').strip()
            p_cn = (ri.vehicle_plate_cn or '').strip()
            desc = ri.service_description or ''
            weight = (ri.weight_class or '').strip()

            vehicle_tag = None
            cont_m = re.search(r'\b(Cont\s*\(\d+\)|Cont\s*\d+|Xe\s*\d+T|\d+(?:[,\.]\d+)?T)\b', f"{desc} {weight}", re.IGNORECASE)
            if cont_m:
                vehicle_tag = cont_m.group(1).title()
            elif weight and any(k in weight.lower() for k in ['cont', 'xe', 't']):
                vehicle_tag = weight

            if p_vn:
                tag_clean = re.sub(r'[()]', '', vehicle_tag).strip() if vehicle_tag else None
                _add(p_vn, label=f"{p_vn} ({tag_clean})" if tag_clean else p_vn)
            elif p_cn:
                # Xe Trung Quốc chỉ tính là xe riêng nếu nó KHÔNG phải xe trung chuyển của xe VN trong lô
                is_transit = any(sub in transit_plates for sub in re.split(r'[\s,\n/]+', p_cn.lower()) if sub)
                if not is_transit:
                    _add(p_cn, label=f"Xe TQ - {p_cn}")

        # Pass 2: explicit plates from operating costs
        for cost in self.active_operating_costs:
            c_plate = (cost.vehicle_plate or '').strip()
            if not c_plate:
                continue
            is_transit = any(sub in transit_plates for sub in re.split(r'[\s,\n/]+', c_plate.lower()) if sub)
            if not is_transit:
                _add(c_plate)

        # Pass 3: standalone vehicle tags from revenue items ONLY IF not already represented by a vehicle plate
        for ri in self.active_revenue_items:
            p_vn = (ri.vehicle_plate_vn or '').strip()
            p_cn = (ri.vehicle_plate_cn or '').strip()
            if not p_vn and not p_cn:
                desc = ri.service_description or ''
                weight = (ri.weight_class or '').strip()
                cont_m = re.search(r'\b(Cont\s*\(\d+\)|Cont\s*\d+|Xe\s*\d+T|\d+(?:[,\.]\d+)?T)\b', f"{desc} {weight}", re.IGNORECASE)
                tag = cont_m.group(1).title() if cont_m else (weight if any(k in weight.lower() for k in ['cont', 'xe', 't']) else None)
                if tag:
                    norm_tag = re.sub(r'[^a-zA-Z0-9]', '', tag).lower()
                    if not any(norm_tag in re.sub(r'[^a-zA-Z0-9]', '', v['label']).lower() for v in vehicles):
                        _add(tag, label=tag)

        # Sắp xếp xe logic chuẩn logistics: Cont 1, Cont 2... trước, các xe tải trọng tấn (8T, 10T...) tiếp theo
        def _sort_key(v):
            lbl = v['label'].lower()
            m_cont = re.search(r'cont\s*\(?(\d+)\)?', lbl)
            if m_cont:
                return (0, int(m_cont.group(1)), lbl)
            m_t = re.search(r'(\d+)\s*t\b', lbl)
            if m_t:
                return (1, int(m_t.group(1)), lbl)
            return (2, 0, lbl)

        vehicles.sort(key=_sort_key)
        return vehicles

    @property
    def vehicles_breakdown(self):
        """
        Bóc tách toàn diện Doanh thu và Chi phí của lô hàng theo từng xe cụ thể
        để hiển thị trực quan đồng thời trên cùng 1 tab/trang.
        """
        vehicles = self.distinct_vehicles
        all_ri = list(self.active_revenue_items)
        all_costs = list(self.root_operating_costs)

        breakdown = []
        assigned_ri = set()
        assigned_costs = set()

        # Build list of vehicle groups
        for idx, v in enumerate(vehicles, 1):
            plate = v['plate'].strip()
            label = v['label'].strip()

            v_ri = []
            for ri in all_ri:
                if ri.id in assigned_ri:
                    continue
                if _item_matches_vehicle(ri, plate, label):
                    v_ri.append(ri)
                    assigned_ri.add(ri.id)

            v_costs = []
            for c in all_costs:
                if c.id in assigned_costs:
                    continue
                if _item_matches_vehicle(c, plate, label):
                    v_costs.append(c)
                    assigned_costs.add(c.id)

            # Sắp xếp các mục theo đúng 8 slot tiêu chuẩn
            v_ri.sort(key=lambda x: (classify_standard_vehicle_slot(x), x.id or 0))
            v_costs.sort(key=lambda x: (classify_standard_vehicle_slot(x), x.id or 0))

            all_v_items = []
            for ri in v_ri:
                all_v_items.append({
                    'type': 'revenue',
                    'slot': classify_standard_vehicle_slot(ri),
                    'obj': ri
                })
            for c in v_costs:
                all_v_items.append({
                    'type': 'cost',
                    'slot': classify_standard_vehicle_slot(c),
                    'obj': c
                })
            all_v_items.sort(key=lambda x: (x['slot'], x['obj'].id or 0))

            sell = sum(ri.effective_total_sell_price for ri in v_ri) + sum(c.effective_sell_price for c in v_costs)
            buy = sum(ri.effective_total_buy_price for ri in v_ri)
            ops = sum(c.effective_total_amount for c in v_costs)
            profit = sell - buy - ops

            # Thu thập biển số xe Trung Quốc trung chuyển (nếu có)
            cn_plates = []
            for ri in v_ri:
                if ri.vehicle_plate_cn and ri.vehicle_plate_cn.strip():
                    for cp in re.split(r'[\n,]+', ri.vehicle_plate_cn.strip()):
                        cp_clean = cp.strip()
                        if cp_clean and cp_clean not in cn_plates:
                            cn_plates.append(cp_clean)

            breakdown.append({
                'index': idx,
                'plate': plate,
                'label': label,
                'transit_cn': ' / '.join(cn_plates) if cn_plates else None,
                'vehicle_items': all_v_items,
                'items': all_v_items,
                'revenue_items': v_ri,
                'operating_costs': v_costs,
                'total_sell': sell,
                'total_buy': buy,
                'total_ops': ops,
                'net_profit': profit
            })

        # Remaining unassigned items -> Chi phí chung của lô hàng
        general_ri = [ri for ri in all_ri if ri.id not in assigned_ri]
        general_costs = [c for c in all_costs if c.id not in assigned_costs]

        if general_ri or general_costs or not breakdown:
            sell_gen = sum(ri.effective_total_sell_price for ri in general_ri) + sum(c.effective_sell_price for c in general_costs)
            buy_gen = sum(ri.effective_total_buy_price for ri in general_ri)
            ops_gen = sum(c.effective_total_amount for c in general_costs)
            profit_gen = sell_gen - buy_gen - ops_gen

            gen_items = []
            for ri in general_ri:
                gen_items.append({
                    'type': 'revenue',
                    'slot': classify_standard_vehicle_slot(ri),
                    'obj': ri
                })
            for c in general_costs:
                gen_items.append({
                    'type': 'cost',
                    'slot': classify_standard_vehicle_slot(c),
                    'obj': c
                })
            gen_items.sort(key=lambda x: (x['slot'], x['obj'].id or 0))

            breakdown.append({
                'index': None,
                'plate': 'general',
                'label': 'Chi Phí Chung Của Lô Hàng (DVTK, Hải Quan, Quatest...)',
                'transit_cn': None,
                'vehicle_items': gen_items,
                'items': gen_items,
                'revenue_items': general_ri,
                'operating_costs': general_costs,
                'total_sell': sell_gen,
                'total_buy': buy_gen,
                'total_ops': ops_gen,
                'net_profit': profit_gen
            })

        return breakdown

    def ensure_standard_vehicle_items(self):
        """
        Bảo đảm mỗi xe trong lô hàng đều có đủ 8 mục tiêu chuẩn (từ slot 1 đến 8).
        Nếu mục nào chưa có, tự động tạo mới bản ghi RevenueItem với giá trị 0 đ.
        Bảo toàn 100% doanh thu, chi phí và lợi nhuận của lô.
        """
        vehicles = self.distinct_vehicles
        if not vehicles:
            return 0

        all_ri = list(self.active_revenue_items)
        all_costs = list(self.root_operating_costs)
        created_count = 0

        for v in vehicles:
            plate = v['plate'].strip()
            label = v['label'].strip()
            plate_lower = plate.lower()
            label_lower = label.lower()

            v_items = []
            supplier = None
            weight_class = None
            cn_plate = None

            for ri in all_ri:
                if _item_matches_vehicle(ri, plate, label):
                    v_items.append(ri)
                    if not supplier and ri.supplier:
                        supplier = ri.supplier
                    if not weight_class and ri.weight_class:
                        weight_class = ri.weight_class
                    if not cn_plate and ri.vehicle_plate_cn:
                        cn_plate = ri.vehicle_plate_cn

            for c in all_costs:
                if _item_matches_vehicle(c, plate, label):
                    v_items.append(c)
                    if not supplier and c.supplier_name:
                        supplier = c.supplier_name

            if not weight_class:
                m_cont_tag = re.search(r'\b(Cont\s*\(\d+\)|Cont\s*\d+|Xe\s*\d+T|\d+(?:[,\.]\d+)?T)\b', label, re.IGNORECASE)
                if m_cont_tag:
                    weight_class = m_cont_tag.group(1).title()

            existing_slots = set()
            for it in v_items:
                s = classify_standard_vehicle_slot(it)
                if 1 <= s <= 8:
                    existing_slots.add(s)

            for slot_num in range(1, 9):
                if slot_num not in existing_slots:
                    spec = STANDARD_VEHICLE_SLOTS[slot_num]
                    desc_name = spec['default_name']
                    if slot_num == 8:
                        if 'cont' in label_lower or (weight_class and 'cont' in weight_class.lower()):
                            desc_name = 'Chi phí lưu kho HTT (1 cont TQ = 2 cont VN)'
                        else:
                            desc_name = 'Chi phí lưu kho HTT'

                    is_tq = plate_lower.startswith('xe tq')
                    clean_vn = None if is_tq else plate
                    clean_cn = plate.replace('Xe TQ - ', '').strip() if is_tq else cn_plate

                    new_ri = RevenueItem(
                        lot_id=self.id,
                        supplier=supplier,
                        vehicle_plate_vn=clean_vn,
                        vehicle_plate_cn=clean_cn,
                        weight_class=weight_class,
                        service_description=desc_name,
                        quantity=1.0,
                        buy_price=0.0,
                        buy_price_loading=0.0,
                        sell_price=0.0,
                        total_buy_price_excel=0.0,
                        total_sell_price_excel=0.0,
                        is_deleted=False
                    )
                    db.session.add(new_ri)
                    all_ri.append(new_ri)
                    created_count += 1

        return created_count

    @property
    def total_vehicle_count(self):
        """
        Tổng số xe chạy trong lô hàng này.
        """
        v_list = self.distinct_vehicles
        if v_list:
            return len(v_list)
        transport_items = [ri for ri in self.active_revenue_items if ri.category == 'Vận chuyển']
        if transport_items:
            return len(transport_items)
        max_vc = max([c.vehicle_count or 1 for c in self.active_operating_costs], default=0)
        if max_vc > 1:
            return int(max_vc)
        if self.active_revenue_items or self.active_operating_costs:
            return 1
        return 0

    @property
    def invoice_stats(self):
        """Thống kê chi phí theo phân loại hóa đơn (Có HĐ, Không HĐ, HĐ không TT được)"""
        costs = [c for c in self.operating_costs if not c.is_deleted and not c.is_parent]
        has_inv = [c for c in costs if c.invoice_classification == 'has_invoice']
        no_inv = [c for c in costs if c.invoice_classification == 'no_invoice']
        unpay_inv = [c for c in costs if c.invoice_classification == 'unpayable_invoice']
        return {
            'has_invoice': {
                'count': len(has_inv),
                'total': sum(c.total_amount or 0 for c in has_inv),
                'items': has_inv
            },
            'no_invoice': {
                'count': len(no_inv),
                'total': sum(c.total_amount or 0 for c in no_inv),
                'items': no_inv
            },
            'unpayable_invoice': {
                'count': len(unpay_inv),
                'total': sum(c.total_amount or 0 for c in unpay_inv),
                'items': unpay_inv
            },
            'problematic': {
                'count': len(no_inv) + len(unpay_inv),
                'total': sum(c.total_amount or 0 for c in no_inv) + sum(c.total_amount or 0 for c in unpay_inv),
                'items': no_inv + unpay_inv
            }
        }

    @property
    def costs_by_vehicle(self):
        """
        Phân loại các khoản chi phí vận hành theo từng xe (BKS).
        Trả về dict: { 'BKS_1': [cost1, cost2], ..., 'general': [cost_chung] }
        """
        grouped = {}
        for c in self.active_operating_costs:
            plate = (c.vehicle_plate or '').strip()
            key = plate if plate and plate.lower() not in ('none', '-', 'nan') else 'general'
            if key not in grouped:
                grouped[key] = []
            grouped[key].append(c)
        return grouped

    def to_dict(self):
        return {
            'id': self.id,
            'lot_label': self.lot_label or f"Lô #{self.id}",
            'customer_name': self.customer.name if self.customer else '',
            'company': self.company or '',
            'customs_declaration': self.customs_declaration or '',
            'month': self.month,
            'year': self.year,
            'start_date': self.start_date.strftime('%d/%m/%Y') if self.start_date else '',
            'end_date': self.end_date.strftime('%d/%m/%Y') if self.end_date else '',
            'status': self.status,
            'cost_status': self.cost_status,
            'assigned_to': self.assigned_to,
            'assignee_name': self.assignee.full_name if self.assignee else 'Chưa gán',
            'cost_deadline': self.cost_deadline.strftime('%d/%m/%Y') if self.cost_deadline else '',
            'total_sell_revenue': self.total_sell_revenue,
            'total_buy_cost': self.total_buy_cost,
            'total_operating_cost': self.total_operating_cost,
            'gross_profit': self.gross_profit,
            'net_profit': self.net_profit,
            'profit_margin': round(self.profit_margin, 1),
            'operating_cost_count': sum(1 for cost in self.operating_costs if not cost.is_deleted),
            'revenue_item_count': len(self.active_revenue_items),
            'is_sales_lot': self.is_sales_lot,
            'is_unresolved_cpvh': self.is_unresolved_cpvh,
            'source_type': self.source_type,
            'display_lot_label': self.display_lot_label,
            'distinct_vehicles': self.distinct_vehicles,
            'total_vehicle_count': self.total_vehicle_count
        }

def classify_service_category(raw_desc, fallback_hint=None):
    """Phân loại nghiệp vụ chuẩn hóa 6 nhóm: Cửa khẩu, Tờ khai, Bốc xếp, Kiểm định, Phụ phí, Vận chuyển"""
    raw = (raw_desc or '').strip()
    hint = (fallback_hint or '').strip()
    combined = f"{raw} {hint}".lower()
    
    desc_nfc = unicodedata.normalize('NFC', combined)
    desc_ascii = ''.join(c for c in unicodedata.normalize('NFD', combined) if unicodedata.category(c) != 'Mn')
    
    # 1. Kiểm định / Giám định / Quatest / Kiểm dịch
    if any(k in desc_nfc for k in ['quatest', 'lấy mẫu', 'kiểm định', 'giám định', 'giám đinh', 'kiểm dịch', 'kiểm tra chất lượng']) or \
       any(k in desc_ascii for k in ['quatest', 'lay mau', 'kiem dinh', 'giam dinh', 'kiem dich', 'kiem tra chat luong']):
        return 'Kiểm định'
        
    # 2. Bốc xếp / Sang tải / Nâng hạ / Bốc dỡ
    if any(k in desc_nfc for k in ['bốc xếp', 'bốp xếp', 'boc xep', 'sang tải', 'sang hàng', 'hạ hàng', 'nâng hạ', 'sang xe', 'cởi bạt', 'pallet', 'cơ giới sang', 'công nhân hạ']) or \
       any(k in desc_ascii for k in ['boc xep', 'bop xep', 'sang tai', 'sang hang', 'ha hang', 'nang ha', 'sang xe', 'coi bat', 'pallet', 'co gioi sang', 'cong nhan ha']):
        return 'Bốc xếp'
        
    # 3. Tờ khai / Hải quan / Thủ tục thông quan / Giám sát / Hồ sơ
    if any(k in desc_nfc for k in ['tờ khai', 'dvtk', 'dvtkhq', 'hải quan', 'thông quan', 'hồ sơ', 'tiếp nhận', 'giám sát', 'cơ động', 'trả giấy']) or \
       any(k in desc_ascii for k in ['to khai', 'dvtk', 'dvtkhq', 'hai quan', 'thong quan', 'ho so', 'tiep nhan', 'giam sat', 'co dong', 'tra giay']) or \
       re.search(r'\b(hq|dvtk|hs)\b', desc_ascii):
        return 'Tờ khai'
        
    # 4. Cửa khẩu / Bến bãi / CSHT / Biên phòng / Phương tiện
    if any(k in desc_nfc for k in ['cửa khẩu', 'cơ sở hạ tầng', 'csht', 'bến bãi', 'vé xe', 'vé cổng', 'cổng b1', 'biên phòng', 'tem xe', 'dấu đầu xe', 'mái che', 'mua phí xe', 'xe trung quốc']) or \
       any(k in desc_ascii for k in ['cua khau', 'co so ha tang', 'csht', 'ben bai', 've xe', 've cong', 'cong b1', 'bien phong', 'tem xe', 'dau dau xe', 'mai che', 'mua phi xe', 'xe trung quoc']):
        return 'Cửa khẩu'
        
    # 5. Phụ phí / Chi phí khác
    if any(k in desc_nfc for k in ['lưu ca', 'lưu kho', 'hủy xe', 'phạt', 'xử phạt', 'ngủ đêm', 'bảo hiểm', 'ổ khóa', 'thuê lái xe']) or \
       any(k in desc_ascii for k in ['luu ca', 'luu kho', 'huy xe', 'phat', 'xu phat', 'ngu dem', 'bao hiem', 'o khoa', 'thue lai xe']):
        return 'Phụ phí'
        
    # 6. Fallback based on hint
    if hint:
        hint_ascii = ''.join(c for c in unicodedata.normalize('NFD', hint.lower()) if unicodedata.category(c) != 'Mn')
        if any(k in hint_ascii for k in ['cua khau', 'ben bai', 'csht', 'bien phong']):
            return 'Cửa khẩu'
        if any(k in hint_ascii for k in ['to khai', 'thong quan', 'hai quan']):
            return 'Tờ khai'
        if any(k in hint_ascii for k in ['boc xep', 'bop xep', 'sang tai', 'nang ha']):
            return 'Bốc xếp'
        if any(k in hint_ascii for k in ['kiem dinh', 'kiem dich', 'quatest']):
            return 'Kiểm định'
            
    return 'Vận chuyển'

class RevenueItem(db.Model):
    __tablename__ = 'revenue_items'
    
    id = db.Column(db.Integer, primary_key=True)
    lot_id = db.Column(db.Integer, db.ForeignKey('lots.id'), nullable=False, index=True)
    
    supplier = db.Column(db.String(200), nullable=True)
    vehicle_plate_cn = db.Column(db.String(50), nullable=True)
    vehicle_plate_vn = db.Column(db.String(50), nullable=True)
    weight_class = db.Column(db.String(50), nullable=True)
    service_description = db.Column(db.Text, nullable=True)
    quantity = db.Column(db.Float, default=1.0)
    
    # Giá mua (CÓ VAT) & Giá bán (CHƯA VAT)
    buy_price = db.Column(db.Float, default=0.0)
    buy_price_loading = db.Column(db.Float, default=0.0)
    sell_price = db.Column(db.Float, default=0.0)
    
    # Phụ phí tiêu chuẩn
    overtime_count = db.Column(db.Float, default=0.0)
    overtime_fee = db.Column(db.Float, default=0.0)
    customs_inspection = db.Column(db.Float, default=0.0)
    infrastructure_fee = db.Column(db.Float, default=0.0)
    ticket_fee = db.Column(db.Float, default=0.0)
    new_machine_surcharge = db.Column(db.Float, default=0.0)
    oversize_surcharge = db.Column(db.Float, default=0.0)
    loading_fee = db.Column(db.Float, default=0.0)
    penalty_fee = db.Column(db.Float, default=0.0)
    
    # Phụ phí bổ sung theo từng sheet
    tan_thanh_fee = db.Column(db.Float, default=0.0)       # Lấy hàng tại Tân Thanh
    thuan_thanh_fee = db.Column(db.Float, default=0.0)     # Trả hàng tại Thuận Thành
    return_dossier_fee = db.Column(db.Float, default=0.0)  # Tiếp nhận hồ sơ quay đầu
    storage_fee = db.Column(db.Float, default=0.0)         # Lưu kho
    penalty_dossier_fee = db.Column(db.Float, default=0.0) # Phí hồ sơ xử phạt
    penalty_payment = db.Column(db.Float, default=0.0)     # Nộp xử phạt
    other_surcharge = db.Column(db.Float, default=0.0)     # Phụ phí khác
    
    # GHNLog specific
    route = db.Column(db.String(200), nullable=True)
    inspection_point = db.Column(db.Float, default=0.0)
    inspection_fee = db.Column(db.Float, default=0.0)
    routing_fee = db.Column(db.Float, default=0.0)
    empty_container = db.Column(db.Float, default=0.0)
    
    # Giá trị từ cột Tổng tiền mua và Tổng tiền bán trong Excel
    total_buy_price_excel = db.Column(db.Float, nullable=True)
    total_sell_price_excel = db.Column(db.Float, nullable=True)
    is_deleted = db.Column(db.Boolean, default=False, index=True)
    deleted_at = db.Column(db.DateTime, nullable=True)
    deleted_by = db.Column(db.Integer, db.ForeignKey('users.id'), nullable=True)
    
    # Kỳ ghi nhận doanh thu & Xuất hóa đơn đầu ra
    revenue_month = db.Column(db.Integer, nullable=True)        # Tháng xuất HĐ / ghi nhận doanh thu (1-12)
    revenue_year = db.Column(db.Integer, nullable=True)         # Năm xuất HĐ (VD: 2026)
    revenue_invoice_date = db.Column(db.Date, nullable=True)     # Ngày xuất HĐ đầu ra
    revenue_invoice_number = db.Column(db.String(100), nullable=True) # Số HĐ đầu ra

    @property
    def effective_revenue_month(self):
        """Tháng ghi nhận doanh thu: ưu tiên revenue_month, hoặc tháng của ngày HĐ, hoặc tháng của Lô"""
        if self.revenue_month:
            return self.revenue_month
        if self.revenue_invoice_date:
            return self.revenue_invoice_date.month
        return self.lot.month if self.lot else None

    @property
    def effective_revenue_year(self):
        """Năm ghi nhận doanh thu: ưu tiên revenue_year, hoặc năm của ngày HĐ, hoặc năm của Lô"""
        if self.revenue_year:
            return self.revenue_year
        if self.revenue_invoice_date:
            return self.revenue_invoice_date.year
        return self.lot.year if self.lot else None

    @property
    def is_deferred_revenue(self):
        """Kiểm tra khoản doanh thu này có bị xuất HĐ lệch tháng so với tháng của Lô hay không"""
        if not self.lot:
            return False
        return (self.effective_revenue_month, self.effective_revenue_year) != (self.lot.month, self.lot.year)
    
    @property
    def total_buy_price(self):
        """Tổng tiền mua: ưu tiên lấy từ cột Tổng tiền mua trong Excel nếu có"""
        if self.total_buy_price_excel is not None:
            return self.total_buy_price_excel
        surcharges = (self.overtime_fee or 0) + (self.inspection_fee or 0) + (self.routing_fee or 0) + (self.empty_container or 0)
        return (self.buy_price or 0) + (self.buy_price_loading or 0) + surcharges

    @property
    def total_sell_price(self):
        """Tổng tiền bán: ưu tiên lấy từ cột Tổng tiền bán trong Excel nếu có"""
        if self.total_sell_price_excel is not None:
            return self.total_sell_price_excel
        surcharges = ((self.overtime_fee or 0) + (self.customs_inspection or 0) + 
                      (self.infrastructure_fee or 0) + (self.ticket_fee or 0) + 
                      (self.new_machine_surcharge or 0) + (self.oversize_surcharge or 0) + 
                      (self.loading_fee or 0) + (self.penalty_fee or 0) + 
                      (self.inspection_fee or 0) + (self.routing_fee or 0) + (self.empty_container or 0) +
                      (self.tan_thanh_fee or 0) + (self.thuan_thanh_fee or 0) +
                      (self.return_dossier_fee or 0) + (self.storage_fee or 0) +
                      (self.penalty_dossier_fee or 0) + (self.penalty_payment or 0) +
                      (self.other_surcharge or 0))
        return (self.sell_price or 0) + surcharges

    # Chi phí con bóc tách gắn với khoản cước này
    sub_costs = db.relationship('OperatingCost', foreign_keys='OperatingCost.parent_revenue_item_id', backref='parent_revenue_item', cascade='all, delete-orphan', lazy='selectin')

    @property
    def active_sub_costs(self):
        """Danh sách các khoản chi phí con bóc tách gắn vào mục này"""
        if not self.sub_costs:
            return []
        return [c for c in self.sub_costs if not c.is_deleted]

    @property
    def is_parent(self):
        return len(self.active_sub_costs) > 0

    @property
    def effective_total_buy_price(self):
        """Nếu có khoản con bóc tách thì tự động lấy tổng mua từ các con, ngược lại lấy giá trị gốc"""
        active_children = self.active_sub_costs
        if active_children:
            return sum(c.effective_total_amount for c in active_children)
        return self.total_buy_price

    @property
    def has_custom_sell_price(self):
        """Kiểm tra có điền giá bán riêng (> 0) hay không"""
        return self.sell_price is not None and self.sell_price > 0

    @property
    def has_sub_sell_prices(self):
        """Kiểm tra có bất kỳ khoản con nào có giá bán riêng (> 0) hay không"""
        return any(c.sell_price is not None and c.sell_price > 0 for c in self.active_sub_costs)

    @property
    def effective_total_sell_price(self):
        """Nếu có khoản con bóc tách:
        - Nếu có con nhập giá bán riêng (> 0) thì lấy tổng con
        - Nếu các con đều chọn không điền giá bán (thu 1 cục ở mục cha) thì lấy giá trị gốc của mục cha
        Ngược lại không có con: lấy giá trị gốc"""
        active_children = self.active_sub_costs
        if active_children:
            children_with_sell = [c for c in active_children if c.sell_price is not None and c.sell_price > 0]
            if children_with_sell:
                return sum(c.effective_sell_price for c in children_with_sell)
            return self.total_sell_price or 0.0
        return self.total_sell_price or 0.0

    @property
    def effective_profit(self):
        """Lợi nhuận gộp (Giá bán ra - Chi phí mua vào)"""
        return (self.effective_total_sell_price or 0.0) - (self.effective_total_buy_price or 0.0)

    @property
    def category(self):
        """Phân loại nghiệp vụ chuẩn hóa: Cửa khẩu, Tờ khai, Bốc xếp, Kiểm định, Phụ phí, Vận chuyển"""
        return classify_service_category(self.service_description, self.weight_class)

    @property
    def display_description(self):
        """Tên dịch vụ viết rõ ràng, mở rộng viết tắt (VD: DVTK TQ -> Dịch vụ tờ khai Trung Quốc)"""
        desc = self.service_description or ''
        if not desc:
            return 'Cước vận chuyển hàng hóa'
        # Viết đầy đủ DVTK TQ -> Dịch vụ tờ khai Trung Quốc
        if re.search(r'\bDVTK\s*TQ\b', desc, re.IGNORECASE):
            return re.sub(r'\bDVTK\s*TQ\b', 'Dịch vụ tờ khai Trung Quốc', desc, flags=re.IGNORECASE)
        # Viết đầy đủ DVTK HQ -> Dịch vụ tờ khai Hải quan
        if re.search(r'\bDVTK\s*HQ\b', desc, re.IGNORECASE):
            return re.sub(r'\bDVTK\s*HQ\b', 'Dịch vụ tờ khai Hải quan', desc, flags=re.IGNORECASE)
        if re.search(r'\bDVTKHQ\b', desc, re.IGNORECASE):
            return re.sub(r'\bDVTKHQ\b', 'Dịch vụ tờ khai Hải quan', desc, flags=re.IGNORECASE)
        if desc.strip().upper() == 'DVTK':
            return 'Dịch vụ tờ khai'
        return desc

    def to_dict(self):
        return {
            'id': self.id,
            'supplier': self.supplier or '',
            'vehicle_plate': self.vehicle_plate_vn or self.vehicle_plate_cn or '',
            'weight_class': self.weight_class or '',
            'service_description': self.service_description or '',
            'category': self.category,
            'quantity': self.quantity or 1,
            'buy_price': self.buy_price or 0,
            'sell_price': self.sell_price or 0,
            'total_buy_price': self.total_buy_price,
            'total_sell_price': self.total_sell_price,
            'overtime_fee': self.overtime_fee or 0,
            'customs_inspection': self.customs_inspection or 0,
            'infrastructure_fee': self.infrastructure_fee or 0,
            'ticket_fee': self.ticket_fee or 0,
            'loading_fee': self.loading_fee or 0,
            'revenue_month': self.effective_revenue_month,
            'revenue_year': self.effective_revenue_year,
            'is_deferred_revenue': self.is_deferred_revenue,
            'revenue_invoice_date': self.revenue_invoice_date.strftime('%d/%m/%Y') if self.revenue_invoice_date else '',
            'revenue_invoice_number': self.revenue_invoice_number or ''
        }

class OperatingCost(db.Model):
    __tablename__ = 'operating_costs'
    
    id = db.Column(db.Integer, primary_key=True)
    lot_id = db.Column(db.Integer, db.ForeignKey('lots.id'), nullable=False, index=True)
    parent_cost_id = db.Column(db.Integer, db.ForeignKey('operating_costs.id', ondelete='CASCADE'), nullable=True, index=True)
    parent_revenue_item_id = db.Column(db.Integer, db.ForeignKey('revenue_items.id', ondelete='CASCADE'), nullable=True, index=True)

    # Relationships
    sub_costs = db.relationship('OperatingCost', foreign_keys=[parent_cost_id], backref=db.backref('parent_cost', remote_side=[id]), cascade='all, delete-orphan', lazy='selectin')
    
    cost_type = db.Column(db.String(100), nullable=True)  # Phí thông quan, Phí cửa khẩu...
    description = db.Column(db.Text, nullable=False)       # Nội dung chi tiết
    vehicle_plate = db.Column(db.String(50), nullable=True) # BKS
    vehicle_count = db.Column(db.Float, default=1.0)
    unit_price = db.Column(db.Float, default=0.0)
    total_amount = db.Column(db.Float, default=0.0)        # Đơn giá * SL xe (Giá Mua Vào)
    sell_price = db.Column(db.Float, nullable=True, default=None)          # Giá Bán Ra thu khách (nếu có, None nếu thu trọn gói ở mục cha)
    
    # Kỳ xuất HĐ / ghi nhận doanh thu bán ra nếu có
    revenue_month = db.Column(db.Integer, nullable=True)
    revenue_year = db.Column(db.Integer, nullable=True)
    revenue_invoice_date = db.Column(db.Date, nullable=True)
    revenue_invoice_number = db.Column(db.String(100), nullable=True)
    
    # Chứng từ (bắt buộc khi hoàn thành)
    invoice_type = db.Column(db.String(100), nullable=True)  # Hóa đơn GTGT, Phiếu thu, Vé xe...
    invoice_symbol = db.Column(db.String(50), nullable=True)
    invoice_number = db.Column(db.String(50), nullable=True)
    document_date = db.Column(db.Date, nullable=True)
    supplier_tax_code = db.Column(db.String(50), nullable=True)
    supplier_name = db.Column(db.String(300), nullable=True)
    
    note = db.Column(db.Text, nullable=True)
    pic = db.Column(db.String(100), nullable=True)
    cost_amount = db.Column(db.Float, default=0.0)
    vat_amount = db.Column(db.Float, default=0.0)
    payment_method = db.Column(db.String(50), default='Tiền mặt') # UNC / Tiền mặt
    
    filled_by = db.Column(db.Integer, db.ForeignKey('users.id'), nullable=True)
    filled_at = db.Column(db.DateTime, default=datetime.utcnow)
    is_deleted = db.Column(db.Boolean, default=False, index=True)
    deleted_at = db.Column(db.DateTime, nullable=True)
    deleted_by = db.Column(db.Integer, db.ForeignKey('users.id'), nullable=True)
    source_sheet = db.Column(db.String(50), nullable=True, index=True)
    source_row = db.Column(db.Integer, nullable=True)
    source_payload = db.Column(db.Text, nullable=True)
    
    filler = db.relationship('User', foreign_keys=[filled_by])

    invoice_classification_manual = db.Column('invoice_classification', db.String(50), nullable=True, default=None)

    @property
    def active_sub_costs(self):
        """Danh sách các khoản chi con còn hiệu lực (chưa xóa)"""
        if not self.sub_costs:
            return []
        return [c for c in self.sub_costs if not c.is_deleted]

    @property
    def is_parent(self):
        return len(self.active_sub_costs) > 0

    @property
    def is_child(self):
        return bool(self.parent_cost_id or self.parent_revenue_item_id)

    @property
    def effective_total_amount(self):
        """Tổng tiền mua: nếu có con thì bằng tổng tiền các con, ngược lại lấy giá trị gốc"""
        active_children = self.active_sub_costs
        if active_children:
            return sum(c.effective_total_amount for c in active_children)
        return self.total_amount or 0.0

    @property
    def has_custom_sell_price(self):
        """Kiểm tra khoản chi phí này có điền giá bán riêng (> 0) hay không"""
        return self.sell_price is not None and self.sell_price > 0

    @property
    def has_sub_sell_prices(self):
        """Kiểm tra có bất kỳ khoản con nào có giá bán riêng (> 0) hay không"""
        return any(c.sell_price is not None and c.sell_price > 0 for c in self.active_sub_costs)

    @property
    def effective_sell_price(self):
        """Giá bán ra:
        - Nếu có con:
          + Nếu có khoản con nhập giá bán riêng (> 0): bằng tổng con có giá bán
          + Nếu các con đều chọn không điền giá bán (thu 1 cục ở mục cha): lấy giá bán của mục cha
        - Nếu không có con: lấy giá trị gốc của mục cha"""
        active_children = self.active_sub_costs
        if active_children:
            children_with_sell = [c for c in active_children if c.sell_price is not None and c.sell_price > 0]
            if children_with_sell:
                return sum(c.effective_sell_price for c in children_with_sell)
            return self.sell_price or 0.0
        return self.sell_price or 0.0

    @property
    def effective_profit(self):
        """Lợi nhuận gộp (Giá bán ra - Chi phí mua vào)"""
        return (self.effective_sell_price or 0.0) - (self.effective_total_amount or 0.0)

    @property
    def category(self):
        """Phân loại nghiệp vụ chuẩn hóa 6 nhóm: Cửa khẩu, Tờ khai, Bốc xếp, Kiểm định, Phụ phí, Vận chuyển"""
        return classify_service_category(self.description, self.cost_type)

    @property
    def display_cost_type(self):
        """Tên phân loại chi phí chuẩn hóa"""
        return self.category

    @property
    def display_description(self):
        """Tên chi phí viết rõ ràng, mở rộng viết tắt (VD: DVTK TQ -> Dịch vụ tờ khai Trung Quốc)"""
        desc = self.description or ''
        if not desc:
            return 'Chi phí vận hành'
        if re.search(r'\bDVTK\s*TQ\b', desc, re.IGNORECASE):
            return re.sub(r'\bDVTK\s*TQ\b', 'Dịch vụ tờ khai Trung Quốc', desc, flags=re.IGNORECASE)
        if re.search(r'\bDVTK\s*HQ\b', desc, re.IGNORECASE):
            return re.sub(r'\bDVTK\s*HQ\b', 'Dịch vụ tờ khai Hải quan', desc, flags=re.IGNORECASE)
        if re.search(r'\bDVTKHQ\b', desc, re.IGNORECASE):
            return re.sub(r'\bDVTKHQ\b', 'Dịch vụ tờ khai Hải quan', desc, flags=re.IGNORECASE)
        if desc.strip().upper() == 'DVTK':
            return 'Dịch vụ tờ khai'
        return desc

    @property
    def invoice_classification(self):
        """Phân loại hóa đơn: 'has_invoice', 'no_invoice', 'unpayable_invoice'"""
        if self.invoice_classification_manual:
            return self.invoice_classification_manual
        inv_type = (self.invoice_type or '').strip().lower()
        inv_type_nfc = re.sub(r'[đĐ]', 'd', inv_type)
        if not inv_type or 'không' in inv_type or 'khong' in inv_type_nfc:
            return 'no_invoice'
        if 'hóa đơn' in inv_type or 'hoa don' in inv_type_nfc or 'hdgtgt' in inv_type_nfc or 'hd gtgt' in inv_type_nfc:
            return 'has_invoice' if self.invoice_number else 'no_invoice'
        # Phiếu chi, Phiếu thu, Vé xe = có chứng từ nhưng không phải HĐ GTGT
        return 'unpayable_invoice'

    @invoice_classification.setter
    def invoice_classification(self, value):
        self.invoice_classification_manual = value

    @property
    def invoice_classification_label(self):
        """Label tiếng Việt cho phân loại hóa đơn"""
        cls = self.invoice_classification
        if cls == 'has_invoice':
            return 'Có HĐ'
        elif cls == 'no_invoice':
            return 'Không HĐ'
        return 'HĐ không TT được'

    @property
    def has_invoice_file(self):
        """Kiểm tra dòng chi phí đã có file/ảnh hóa đơn đính kèm hay chưa"""
        if hasattr(self, '_cached_has_file'):
            return self._cached_has_file
        if hasattr(self, '_cached_latest_media'):
            return self._cached_latest_media is not None
        try:
            return self.bill_media_items.count() > 0
        except Exception:
            return False

    @property
    def latest_invoice_media(self):
        """Lấy file hóa đơn gần nhất đính kèm dòng chi phí này"""
        if hasattr(self, '_cached_latest_media'):
            return self._cached_latest_media
        try:
            from app.models import CashAdvanceBillMedia
            return self.bill_media_items.order_by(CashAdvanceBillMedia.created_at.desc()).first()
        except Exception:
            return None

    @property
    def effective_revenue_month(self):
        """Tháng ghi nhận doanh thu bán ra: ưu tiên revenue_month, hoặc tháng của ngày HĐ, hoặc tháng của Lô"""
        if self.revenue_month:
            return self.revenue_month
        if self.revenue_invoice_date:
            return self.revenue_invoice_date.month
        return self.lot.month if self.lot else None

    @property
    def effective_revenue_year(self):
        """Năm ghi nhận doanh thu bán ra: ưu tiên revenue_year, hoặc năm của ngày HĐ, hoặc năm của Lô"""
        if self.revenue_year:
            return self.revenue_year
        if self.revenue_invoice_date:
            return self.revenue_invoice_date.year
        return self.lot.year if self.lot else None

    @property
    def is_deferred_revenue(self):
        """Kiểm tra khoản doanh thu bán ra này có bị xuất HĐ lệch tháng so với tháng của Lô hay không"""
        if not self.lot or not self.sell_price or self.sell_price <= 0:
            return False
        return (self.effective_revenue_month, self.effective_revenue_year) != (self.lot.month, self.lot.year)

    def to_dict(self):
        return {
            'id': self.id,
            'lot_id': self.lot_id,
            'cost_type': self.cost_type or '',
            'category': self.category,
            'description': self.description or '',
            'display_description': self.display_description,
            'vehicle_plate': self.vehicle_plate or '',
            'vehicle_count': self.vehicle_count or 1,
            'unit_price': self.unit_price or 0,
            'total_amount': self.total_amount or 0,
            'sell_price': self.sell_price or 0,
            'invoice_type': self.invoice_type or '',
            'invoice_symbol': self.invoice_symbol or '',
            'invoice_number': self.invoice_number or '',
            'document_date': self.document_date.strftime('%d/%m/%Y') if self.document_date else '',
            'supplier_tax_code': self.supplier_tax_code or '',
            'supplier_name': self.supplier_name or '',
            'note': self.note or '',
            'pic': self.pic or '',
            'payment_method': self.payment_method or 'Tiền mặt',
            'filled_by_name': self.filler.full_name if self.filler else '',
            'invoice_classification': self.invoice_classification,
            'invoice_classification_label': self.invoice_classification_label,
            'has_invoice_file': self.has_invoice_file,
            'invoice_media_id': self.latest_invoice_media.id if self.latest_invoice_media else None,
            'cost_amount': self.cost_amount or 0,
            'vat_amount': self.vat_amount or 0,
            'revenue_month': self.effective_revenue_month,
            'revenue_year': self.effective_revenue_year,
            'is_deferred_revenue': self.is_deferred_revenue,
            'revenue_invoice_date': self.revenue_invoice_date.strftime('%d/%m/%Y') if self.revenue_invoice_date else '',
            'revenue_invoice_number': self.revenue_invoice_number or ''
        }

class CostEntryTask(db.Model):
    __tablename__ = 'cost_entry_tasks'
    
    id = db.Column(db.Integer, primary_key=True)
    lot_id = db.Column(db.Integer, db.ForeignKey('lots.id'), nullable=False)
    assigned_to = db.Column(db.Integer, db.ForeignKey('users.id'), nullable=False)
    deadline = db.Column(db.Date, nullable=False)
    status = db.Column(db.String(20), default='pending')  # 'pending', 'reminded', 'overdue', 'completed'
    reminder_count = db.Column(db.Integer, default=0)
    last_reminded_at = db.Column(db.DateTime, nullable=True)
    completed_at = db.Column(db.DateTime, nullable=True)
    created_by = db.Column(db.Integer, db.ForeignKey('users.id'), nullable=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    
    logs = db.relationship('ReminderLog', backref='task', cascade='all, delete-orphan', lazy='dynamic')
    
    @property
    def days_remaining(self):
        if not self.deadline:
            return 0
        today = date.today()
        return (self.deadline - today).days

    @property
    def is_overdue(self):
        return self.status != 'completed' and self.days_remaining < 0

    def to_dict(self):
        return {
            'id': self.id,
            'lot_id': self.lot_id,
            'lot_label': self.lot.lot_label if self.lot else '',
            'customer_name': self.lot.customer.name if (self.lot and self.lot.customer) else '',
            'customs_declaration': self.lot.customs_declaration if self.lot else '',
            'assigned_to': self.assigned_to,
            'assignee_name': self.assignee.full_name if self.assignee else '',
            'deadline': self.deadline.strftime('%d/%m/%Y'),
            'days_remaining': self.days_remaining,
            'is_overdue': self.is_overdue,
            'status': 'overdue' if self.is_overdue else self.status,
            'reminder_count': self.reminder_count,
            'last_reminded_at': self.last_reminded_at.strftime('%d/%m/%Y %H:%M') if self.last_reminded_at else ''
        }

class ReminderLog(db.Model):
    __tablename__ = 'reminder_log'
    
    id = db.Column(db.Integer, primary_key=True)
    task_id = db.Column(db.Integer, db.ForeignKey('cost_entry_tasks.id'), nullable=False)
    sent_at = db.Column(db.DateTime, default=datetime.utcnow)
    channel = db.Column(db.String(20), default='telegram')
    message = db.Column(db.Text, nullable=False)
    status = db.Column(db.String(20), default='sent')


class CashAdvanceMonthly(db.Model):
    __tablename__ = 'cash_advance_monthly'
    
    id = db.Column(db.Integer, primary_key=True)
    month = db.Column(db.Integer, nullable=False, index=True)
    year = db.Column(db.Integer, nullable=False, index=True)
    sheet_name = db.Column(db.String(100), nullable=True)
    sheet_gid = db.Column(db.String(50), nullable=True)
    
    opening_balance = db.Column(db.Float, default=0.0)         # Tồn đầu kỳ
    total_company_receipts = db.Column(db.Float, default=0.0)  # Thu từ Công ty
    total_haiban_receipts = db.Column(db.Float, default=0.0)   # Thu từ Hải Bân
    total_other_receipts = db.Column(db.Float, default=0.0)    # Thu khác
    total_haiban_to_company = db.Column(db.Float, default=0.0) # Chi trả Hải Bân về cty
    total_advances_spent = db.Column(db.Float, default=0.0)    # Chi tạm ứng
    total_xuyen = db.Column(db.Float, default=0.0)             # Xuyên
    total_luong_thu = db.Column(db.Float, default=0.0)         # Lương Thu
    total_luong_chi = db.Column(db.Float, default=0.0)         # Lương Chi
    total_truong = db.Column(db.Float, default=0.0)            # Trường
    total_partner = db.Column(db.Float, default=0.0)           # Đối tác
    closing_balance = db.Column(db.Float, default=0.0)         # Tồn cuối kỳ
    
    creator_name = db.Column(db.String(100), default='Trần Xuân Trường')
    last_synced_at = db.Column(db.DateTime, default=datetime.utcnow)
    is_locked = db.Column(db.Boolean, default=False)
    locked_at = db.Column(db.DateTime, nullable=True)
    locked_by = db.Column(db.Integer, db.ForeignKey('users.id'), nullable=True)
    
    # Relationships
    transactions = db.relationship('CashAdvanceTransaction', backref='monthly_sheet', cascade='all, delete-orphan', lazy='dynamic', order_by='CashAdvanceTransaction.row_index')

    __table_args__ = (db.UniqueConstraint('year', 'month', name='uq_cash_advance_month_year'),)

    def to_dict(self):
        return {
            'id': self.id,
            'month': self.month,
            'year': self.year,
            'sheet_name': self.sheet_name,
            'sheet_gid': self.sheet_gid,
            'opening_balance': self.opening_balance,
            'total_company_receipts': self.total_company_receipts,
            'total_haiban_receipts': self.total_haiban_receipts,
            'total_other_receipts': self.total_other_receipts,
            'total_haiban_to_company': self.total_haiban_to_company,
            'total_advances_spent': self.total_advances_spent,
            'total_xuyen': self.total_xuyen,
            'total_luong_thu': self.total_luong_thu,
            'total_luong_chi': self.total_luong_chi,
            'total_truong': self.total_truong,
            'total_partner': self.total_partner,
            'closing_balance': self.closing_balance,
            'creator_name': self.creator_name,
            'is_locked': self.is_locked,
            'locked_at': self.locked_at.strftime('%d/%m/%Y %H:%M') if self.locked_at else None,
            'last_synced_at': self.last_synced_at.strftime('%d/%m/%Y %H:%M') if self.last_synced_at else ''
        }


class CashAdvanceTransaction(db.Model):
    __tablename__ = 'cash_advance_transactions'
    
    id = db.Column(db.Integer, primary_key=True)
    monthly_id = db.Column(db.Integer, db.ForeignKey('cash_advance_monthly.id'), nullable=True, index=True)
    month = db.Column(db.Integer, nullable=False, index=True)
    year = db.Column(db.Integer, nullable=False, index=True)
    row_index = db.Column(db.Integer, default=0)
    external_id = db.Column(db.String(128), nullable=True, unique=True, index=True)
    sync_status = db.Column(db.String(30), default='synced', index=True)
    sync_hash = db.Column(db.String(64), nullable=True)
    is_deleted = db.Column(db.Boolean, default=False, index=True)
    deleted_at = db.Column(db.DateTime, nullable=True)
    deleted_reason = db.Column(db.Text, nullable=True)
    
    trans_date = db.Column(db.String(50), nullable=True)
    content = db.Column(db.Text, nullable=False)
    
    # Nhóm Tuấn
    tuan_ton = db.Column(db.Float, default=0.0)
    tuan_thu_cty = db.Column(db.Float, default=0.0)
    tuan_thu_haiban = db.Column(db.Float, default=0.0)
    tuan_thu_khac = db.Column(db.Float, default=0.0)
    tuan_chi_haiban_cty = db.Column(db.Float, default=0.0)
    tuan_chi = db.Column(db.Float, default=0.0)
    
    # Nhóm nhân sự khác
    xuyen_amount = db.Column(db.Float, default=0.0)
    luong_thu = db.Column(db.Float, default=0.0)
    luong_chi = db.Column(db.Float, default=0.0)
    truong_amount = db.Column(db.Float, default=0.0)
    
    # Đối tác & Chứng từ
    partner_amount = db.Column(db.Float, default=0.0)
    partner_invoice = db.Column(db.String(500), nullable=True)
    bill_link = db.Column(db.String(500), nullable=True)
    advance_refund = db.Column(db.String(100), nullable=True)
    accounting_status = db.Column(db.String(100), nullable=True)
    
    # === PHÂN LOẠI HÓA ĐƠN & HOÀN ỨNG (Chốt kế toán hàng tháng) ===
    invoice_category = db.Column(db.String(20), default='unknown')
    # Giá trị: 'has_invoice', 'no_invoice', 'unknown'
    
    refund_status = db.Column(db.String(20), default='pending')
    # Giá trị: 'pending', 'submitted', 'settled', 'overdue', 'excluded'
    
    refund_deadline = db.Column(db.Date, nullable=True)
    # Tự động = ngày cuối cùng của tháng giao dịch
    
    refund_settled_at = db.Column(db.DateTime, nullable=True)
    # Ngày nhân viên hoàn ứng thực tế
    
    # === LOẠI TRỪ (cho khoản Không HĐ) ===
    exclusion_status = db.Column(db.String(20), nullable=True)
    # Giá trị: None, 'pending_approval', 'approved', 'rejected'
    
    exclusion_requested_at = db.Column(db.DateTime, nullable=True)
    exclusion_approved_at = db.Column(db.DateTime, nullable=True)
    exclusion_approved_by = db.Column(db.Integer, db.ForeignKey('users.id'), nullable=True)
    exclusion_note = db.Column(db.Text, nullable=True)
    # Ghi chú lý do loại trừ
    
    is_manual = db.Column(db.Boolean, default=False)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    updated_at = db.Column(db.DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)

    def to_dict(self):
        return {
            'id': self.id,
            'monthly_id': self.monthly_id,
            'month': self.month,
            'year': self.year,
            'row_index': self.row_index,
            'trans_date': self.trans_date or '',
            'content': self.content or '',
            'tuan_ton': self.tuan_ton or 0.0,
            'tuan_thu_cty': self.tuan_thu_cty or 0.0,
            'tuan_thu_haiban': self.tuan_thu_haiban or 0.0,
            'tuan_thu_khac': self.tuan_thu_khac or 0.0,
            'tuan_chi_haiban_cty': self.tuan_chi_haiban_cty or 0.0,
            'tuan_chi': self.tuan_chi or 0.0,
            'xuyen_amount': self.xuyen_amount or 0.0,
            'luong_thu': self.luong_thu or 0.0,
            'luong_chi': self.luong_chi or 0.0,
            'truong_amount': self.truong_amount or 0.0,
            'partner_amount': self.partner_amount or 0.0,
            'partner_invoice': self.partner_invoice or '',
            'bill_link': self.bill_link or '',
            'advance_refund': self.advance_refund or '',
            'accounting_status': self.accounting_status or '',
            'invoice_category': self.invoice_category or 'unknown',
            'refund_status': self.refund_status or 'pending',
            'refund_deadline': self.refund_deadline.strftime('%d/%m/%Y') if self.refund_deadline else '',
            'refund_settled_at': self.refund_settled_at.strftime('%d/%m/%Y %H:%M') if self.refund_settled_at else '',
            'exclusion_status': self.exclusion_status or '',
            'exclusion_note': self.exclusion_note or '',
            'is_manual': self.is_manual
        }


class CashAdvanceBillMedia(db.Model):
    __tablename__ = 'cash_advance_bill_media'
    
    id = db.Column(db.String(64), primary_key=True)
    file_id = db.Column(db.Text, nullable=True)
    filename = db.Column(db.String(255), default='receipt.jpg')
    mime_type = db.Column(db.String(100), default='image/jpeg')
    file_size = db.Column(db.Integer, default=0)
    data_base64 = db.Column(db.Text, nullable=True)
    storage_url = db.Column(db.Text, nullable=True)
    transaction_id = db.Column(db.Integer, db.ForeignKey('cash_advance_transactions.id', name='fk_cabm_transaction_id'), nullable=True, index=True)
    operating_cost_id = db.Column(db.Integer, db.ForeignKey('operating_costs.id', name='fk_cabm_operating_cost_id'), nullable=True, index=True)
    lot_id = db.Column(db.Integer, db.ForeignKey('lots.id', name='fk_cabm_lot_id'), nullable=True, index=True)
    uploaded_by = db.Column(db.Integer, db.ForeignKey('users.id', name='fk_cabm_uploaded_by'), nullable=True, index=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)

    transaction = db.relationship('CashAdvanceTransaction', foreign_keys=[transaction_id], backref=db.backref('bill_media_items', lazy='dynamic'))
    operating_cost = db.relationship('OperatingCost', foreign_keys=[operating_cost_id], backref=db.backref('bill_media_items', lazy='dynamic'))
    lot = db.relationship('Lot', foreign_keys=[lot_id], backref=db.backref('bill_media_items', lazy='dynamic'))
    uploader = db.relationship('User', foreign_keys=[uploaded_by], backref=db.backref('uploaded_bills', lazy='dynamic'))

    def to_dict(self):
        return {
            'id': self.id,
            'file_id': self.file_id,
            'filename': self.filename,
            'mime_type': self.mime_type,
            'file_size': self.file_size,
            'transaction_id': self.transaction_id,
            'operating_cost_id': self.operating_cost_id,
            'lot_id': self.lot_id,
            'uploaded_by': self.uploaded_by,
            'created_at': self.created_at.strftime('%d/%m/%Y %H:%M') if self.created_at else ''
        }


class CashflowBotProcessedUpdate(db.Model):
    __tablename__ = 'cashflow_bot_processed_updates'

    update_id = db.Column(db.BigInteger, primary_key=True)
    update_type = db.Column(db.String(32), nullable=True)
    chat_id = db.Column(db.String(64), nullable=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)


class CashflowReceiptState(db.Model):
    __tablename__ = 'cashflow_receipt_states'

    media_id = db.Column(db.String(64), primary_key=True)
    image_sha256 = db.Column(db.String(64), nullable=False, index=True)
    chat_id = db.Column(db.String(64), nullable=False, index=True)
    status = db.Column(db.String(20), nullable=False, default='pending', index=True)
    payload_json = db.Column(db.Text, nullable=True)
    sheet_name = db.Column(db.String(100), nullable=True)
    row_index = db.Column(db.Integer, nullable=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    updated_at = db.Column(db.DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)
    confirmed_at = db.Column(db.DateTime, nullable=True)


class AuditLog(db.Model):
    __tablename__ = 'audit_logs'

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey('users.id'), nullable=True, index=True)
    actor = db.Column(db.String(100), nullable=True) # username or automated service
    action = db.Column(db.String(50), nullable=False, index=True)
    target_type = db.Column(db.String(50), nullable=False, index=True) # entity name
    target_id = db.Column(db.String(64), nullable=True, index=True)   # entity id
    before_state = db.Column(db.Text, nullable=True)                  # JSON string before mutation
    after_state = db.Column(db.Text, nullable=True)                   # JSON string after mutation
    reason = db.Column(db.Text, nullable=True)                        # reason for action
    request_id = db.Column(db.String(64), nullable=True, index=True)
    details = db.Column(db.Text, nullable=True)
    ip_address = db.Column(db.String(45), nullable=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow, index=True)

    user = db.relationship('User', backref=db.backref('audit_logs', lazy='dynamic'))

    def to_dict(self):
        return {
            'id': self.id,
            'user_id': self.user_id,
            'actor': self.actor or (self.user.username if self.user else 'system'),
            'username': self.user.username if self.user else self.actor,
            'action': self.action,
            'target_type': self.target_type,
            'target_id': self.target_id,
            'before_state': self.before_state,
            'after_state': self.after_state,
            'reason': self.reason,
            'request_id': self.request_id,
            'details': self.details,
            'ip_address': self.ip_address,
            'created_at': self.created_at.strftime('%d/%m/%Y %H:%M:%S') if self.created_at else ''
        }


class Quotation(db.Model):
    __tablename__ = 'quotations'

    id = db.Column(db.Integer, primary_key=True)
    quote_code = db.Column(db.String(50), unique=True, nullable=False, index=True)
    customer_name = db.Column(db.String(255), nullable=False)
    contact_person = db.Column(db.String(150), nullable=True)
    phone = db.Column(db.String(50), nullable=True)
    created_by = db.Column(db.Integer, db.ForeignKey('users.id'), nullable=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow, index=True)
    valid_days = db.Column(db.Integer, default=15)
    items_json = db.Column(db.Text, nullable=False, default='[]')
    subtotal = db.Column(db.Float, default=0.0)
    vat_percent = db.Column(db.Float, default=10.0)
    vat_amount = db.Column(db.Float, default=0.0)
    total_amount = db.Column(db.Float, default=0.0)
    notes = db.Column(db.Text, nullable=True)
    status = db.Column(db.String(50), default='sent')
    is_deleted = db.Column(db.Boolean, default=False, index=True)

    creator = db.relationship('User', foreign_keys=[created_by])

    def to_dict(self):
        import json
        try:
            items = json.loads(self.items_json or '[]')
        except Exception:
            items = []
        return {
            'id': self.id,
            'quote_code': self.quote_code,
            'customer_name': self.customer_name,
            'contact_person': self.contact_person or '',
            'phone': self.phone or '',
            'created_at': self.created_at.strftime('%d/%m/%Y') if self.created_at else '',
            'valid_days': self.valid_days or 15,
            'items': items,
            'subtotal': self.subtotal or 0.0,
            'vat_percent': self.vat_percent or 10.0,
            'vat_amount': self.vat_amount or 0.0,
            'total_amount': self.total_amount or 0.0,
            'notes': self.notes or '',
            'status': self.status or 'sent',
            'creator_name': self.creator.full_name if self.creator else ''
        }


class MonthlySettlement(db.Model):
    """Bảng chốt kế toán hàng tháng — snapshot tổng hợp cuối kỳ"""
    __tablename__ = 'monthly_settlements'

    id = db.Column(db.Integer, primary_key=True)
    month = db.Column(db.Integer, nullable=False, index=True)
    year = db.Column(db.Integer, nullable=False, index=True)

    # Tổng hợp chi phí
    total_expenses = db.Column(db.Float, default=0.0)        # Tổng chi phí trong tháng
    total_with_invoice = db.Column(db.Float, default=0.0)    # Tổng có HĐ
    total_no_invoice = db.Column(db.Float, default=0.0)      # Tổng không HĐ
    total_settled = db.Column(db.Float, default=0.0)         # Đã hoàn ứng
    total_excluded = db.Column(db.Float, default=0.0)        # Đã loại trừ (sếp duyệt)
    total_overdue = db.Column(db.Float, default=0.0)         # Quá hạn chưa hoàn
    total_to_remit = db.Column(db.Float, default=0.0)        # Số tiền phải gửi về KT

    # Đếm số lượng
    count_total = db.Column(db.Integer, default=0)
    count_with_invoice = db.Column(db.Integer, default=0)
    count_no_invoice = db.Column(db.Integer, default=0)
    count_settled = db.Column(db.Integer, default=0)
    count_excluded = db.Column(db.Integer, default=0)
    count_overdue = db.Column(db.Integer, default=0)
    count_pending = db.Column(db.Integer, default=0)

    # Trạng thái chốt kỳ
    status = db.Column(db.String(20), default='open')        # open, closing, closed
    closed_at = db.Column(db.DateTime, nullable=True)
    closed_by = db.Column(db.Integer, db.ForeignKey('users.id'), nullable=True)
    notes = db.Column(db.Text, nullable=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    updated_at = db.Column(db.DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)

    __table_args__ = (db.UniqueConstraint('year', 'month', name='uq_settlement_year_month'),)

    def to_dict(self):
        return {
            'id': self.id,
            'month': self.month,
            'year': self.year,
            'total_expenses': self.total_expenses,
            'total_with_invoice': self.total_with_invoice,
            'total_no_invoice': self.total_no_invoice,
            'total_settled': self.total_settled,
            'total_excluded': self.total_excluded,
            'total_overdue': self.total_overdue,
            'total_to_remit': self.total_to_remit,
            'count_total': self.count_total,
            'count_with_invoice': self.count_with_invoice,
            'count_no_invoice': self.count_no_invoice,
            'count_settled': self.count_settled,
            'count_excluded': self.count_excluded,
            'count_overdue': self.count_overdue,
            'count_pending': self.count_pending,
            'status': self.status,
            'closed_at': self.closed_at.strftime('%d/%m/%Y %H:%M') if self.closed_at else '',
            'notes': self.notes or ''
        }
