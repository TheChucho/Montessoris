import os
import uuid
from datetime import datetime
from functools import wraps
import math
from decimal import Decimal, InvalidOperation
import smtplib
import threading
from email.message import EmailMessage
from html import escape
from dotenv import load_dotenv

load_dotenv()

from flask import (
    Flask, render_template, request, redirect, url_for, session, flash, jsonify, send_file
)
from flask_mysqldb import MySQL
from werkzeug.security import generate_password_hash, check_password_hash
from werkzeug.utils import secure_filename
from MySQLdb.cursors import DictCursor
from config import Config

app = Flask(__name__)
app.config.from_object(Config)
app.secret_key = os.getenv("SECRET_KEY", "montessori3d_clave_local_2026")

app.config["UPLOAD_FOLDER"] = os.path.join(app.root_path, "static", "uploads")
os.makedirs(app.config["UPLOAD_FOLDER"], exist_ok=True)

ALLOWED_EXTENSIONS = {"png", "jpg", "jpeg", "webp"}
mysql = MySQL(app)

# ============================================================
# FUNCIONES AUXILIARES
# ============================================================
def usuario_logueado():
    return "usuario_id" in session

def es_administrador():
    return session.get("rol") == "Administrador"

def login_required(func):
    @wraps(func)
    def wrapper(*args, **kwargs):
        if not usuario_logueado():
            flash("Debes iniciar sesión para acceder.", "error")
            return redirect(url_for("login"))
        return func(*args, **kwargs)
    return wrapper

def admin_required(func):
    @wraps(func)
    def wrapper(*args, **kwargs):
        if not usuario_logueado():
            flash("Debes iniciar sesión.", "error")
            return redirect(url_for("login"))
        if not es_administrador():
            flash("No tienes permisos de administrador.", "error")
            return redirect(url_for("dashboard"))
        return func(*args, **kwargs)
    return wrapper

def extension_permitida(nombre_archivo):
    return "." in nombre_archivo and nombre_archivo.rsplit(".", 1)[1].lower() in ALLOWED_EXTENSIONS

# ============================================================
# CORREO (NOTIFICACIONES)
# ============================================================
def correo_configurado():
    """True si el .env tiene los datos mínimos para enviar correos."""
    return all(os.getenv(k, "").strip() for k in ("MAIL_HOST", "MAIL_PORT", "MAIL_USER", "MAIL_PASSWORD"))

def _enviar_correo_ahora(destinatarios, asunto, texto, html):
    try:
        host = os.getenv("MAIL_HOST", "").strip()
        puerto = int(os.getenv("MAIL_PORT", "587").strip())
        usuario = os.getenv("MAIL_USER", "").strip()
        clave = os.getenv("MAIL_PASSWORD", "")

        mensaje = EmailMessage()
        mensaje["Subject"] = asunto
        mensaje["From"] = f"Montessori <{usuario}>"
        mensaje["To"] = ", ".join(destinatarios)
        mensaje.set_content(texto)
        mensaje.add_alternative(html, subtype="html")

        if puerto == 465:
            with smtplib.SMTP_SSL(host, puerto, timeout=15) as smtp:
                smtp.login(usuario, clave)
                smtp.send_message(mensaje)
        else:
            with smtplib.SMTP(host, puerto, timeout=15) as smtp:
                smtp.starttls()
                smtp.login(usuario, clave)
                smtp.send_message(mensaje)
        print(f"[CORREO] Enviado a: {', '.join(destinatarios)}")
    except Exception as e:
        print(f"[CORREO] No se pudo enviar: {e}")

def enviar_correo(destinatarios, asunto, texto, html):
    """Envía el correo en segundo plano para que la página no se quede esperando al servidor de correo."""
    if not destinatarios or not correo_configurado():
        return False
    threading.Thread(target=_enviar_correo_ahora, args=(destinatarios, asunto, texto, html), daemon=True).start()
    return True

def notificar_pedido_cancelado(cursor, pedido_id, cancelado_por):
    """Avisa por correo al empleado que registró el pedido y a los administradores.
    Devuelve la lista de destinatarios si se envió, o None si no se pudo enviar."""
    cursor.execute("""
        SELECT p.id, p.fecha, p.metodo_pago, p.semanas_pago, p.abono_semanal, c.nombre AS cliente, c.telefono,
               u.nombre AS empleado, u.correo AS empleado_correo
        FROM pedidos p
        INNER JOIN clientes c ON p.cliente_id = c.id
        LEFT JOIN usuarios u ON p.usuario_id = u.id
        WHERE p.id = %s
    """, (pedido_id,))
    pedido = cursor.fetchone()
    if not pedido:
        return None

    cursor.execute("""
        SELECT pr.nombre, dp.cantidad, dp.subtotal
        FROM detalle_pedidos dp INNER JOIN productos pr ON dp.producto_id = pr.id
        WHERE dp.pedido_id = %s ORDER BY dp.id
    """, (pedido_id,))
    items = cursor.fetchall()

    cursor.execute("SELECT correo FROM usuarios WHERE rol = 'Administrador'")
    candidatos = [pedido["empleado_correo"]] + [r["correo"] for r in cursor.fetchall()] + [os.getenv("NOTIFY_EMAIL", "")]

    destinatarios = []
    for correo in candidatos:
        correo = (correo or "").strip()
        if correo and correo.lower() not in [d.lower() for d in destinatarios]:
            destinatarios.append(correo)

    total = sum(i["subtotal"] for i in items)
    empleado = pedido["empleado"] or "No registrado"
    fecha = pedido["fecha"].strftime("%d/%m/%Y %H:%M") if hasattr(pedido["fecha"], "strftime") else str(pedido["fecha"] or "—")
    asunto = f"Pedido #{pedido_id} cancelado - Montessori"

    plan = ""
    if pedido["metodo_pago"] == "Pago Semanal" and pedido["semanas_pago"]:
        plan = f"{pedido['semanas_pago']} semanas, abono semanal de ${float(pedido['abono_semanal']):,.0f}"
    lineas_texto = "\n".join(f"  - {i['nombre']} x{i['cantidad']}  (${i['subtotal']:,.0f})" for i in items)
    texto = (
        f"El pedido #{pedido_id} fue cancelado.\n\n"
        f"Cliente: {pedido['cliente']} ({pedido['telefono'] or 'sin teléfono'})\n"
        f"Fecha del pedido: {fecha}\n"
        f"Método de pago: {pedido['metodo_pago']}\n"
        + (f"Plan de pago semanal: {plan}\n" if plan else "") +
        f"Empleado que lo registró: {empleado}\n"
        f"Cancelado por: {cancelado_por or '—'}\n\n"
        f"Productos:\n{lineas_texto}\n\n"
        f"Total: ${total:,.0f}\n"
    )
    filas_html = "".join(
        f"<tr><td style='padding:6px 10px;border-bottom:1px solid #eee'>{escape(str(i['nombre']))}</td>"
        f"<td style='padding:6px 10px;border-bottom:1px solid #eee;text-align:center'>{i['cantidad']}</td>"
        f"<td style='padding:6px 10px;border-bottom:1px solid #eee;text-align:right'>${i['subtotal']:,.0f}</td></tr>"
        for i in items
    )
    html = (
        "<div style='font-family:Arial,sans-serif;max-width:560px;color:#2b2b28'>"
        f"<h2 style='color:#6f5138;margin-bottom:4px'>Pedido #{pedido_id} cancelado</h2>"
        "<p style='margin-top:0;color:#6f6c66'>Montessori · Tienda de muebles</p>"
        f"<p><b>Cliente:</b> {escape(str(pedido['cliente']))} ({escape(str(pedido['telefono'] or 'sin teléfono'))})<br>"
        f"<b>Fecha del pedido:</b> {fecha}<br>"
        f"<b>Método de pago:</b> {escape(str(pedido['metodo_pago']))}<br>"
        + (f"<b>Plan de pago semanal:</b> {escape(plan)}<br>" if plan else "") +
        f"<b>Empleado que lo registró:</b> {escape(empleado)}<br>"
        f"<b>Cancelado por:</b> {escape(str(cancelado_por or '—'))}</p>"
        "<table style='border-collapse:collapse;width:100%'>"
        "<tr style='background:#f5f1ec'><th style='padding:6px 10px;text-align:left'>Producto</th>"
        "<th style='padding:6px 10px'>Cant.</th><th style='padding:6px 10px;text-align:right'>Subtotal</th></tr>"
        f"{filas_html}</table>"
        f"<p style='text-align:right;font-size:16px'><b>Total: ${total:,.0f}</b></p>"
        "</div>"
    )
    return destinatarios if enviar_correo(destinatarios, asunto, texto, html) else None

def guardar_imagen(archivo):
    if not archivo or archivo.filename == "" or not extension_permitida(archivo.filename):
        return None
    nombre_original = secure_filename(archivo.filename)
    extension = nombre_original.rsplit(".", 1)[1].lower()
    nombre_unico = f"{uuid.uuid4().hex}.{extension}"
    ruta = os.path.join(app.config["UPLOAD_FOLDER"], nombre_unico)
    archivo.save(ruta)
    return nombre_unico

def obtener_promocion_activa(cursor, producto_id, categoria_id):
    cursor.execute("""
        SELECT id, porcentaje, fecha_inicio, fecha_fin, descripcion
        FROM promociones WHERE producto_id = %s AND activo = TRUE AND NOW() BETWEEN fecha_inicio AND fecha_fin
        ORDER BY porcentaje DESC LIMIT 1
    """, (producto_id,))
    promo = cursor.fetchone()
    if promo: return promo

    if categoria_id:
        cursor.execute("""
            SELECT id, porcentaje, fecha_inicio, fecha_fin, descripcion
            FROM promociones WHERE categoria_id = %s AND activo = TRUE AND NOW() BETWEEN fecha_inicio AND fecha_fin
            ORDER BY porcentaje DESC LIMIT 1
        """, (categoria_id,))
        promo = cursor.fetchone()
        if promo: return promo
    return None

def calcular_precio_con_descuento(precio, porcentaje):
    if not porcentaje: return float(precio), 0.0
    precio = float(precio)
    porcentaje = float(porcentaje)
    descuento = precio * (porcentaje / 100)
    return round(precio - descuento, 2), porcentaje

def enriquecer_productos_con_promos(cursor, productos):
    resultado = []
    for producto in productos:
        promo = obtener_promocion_activa(cursor, producto["id"], producto.get("categoria_id"))
        precio_original = float(producto["precio"])
        
        if promo:
            precio_con_desc, porcentaje = calcular_precio_con_descuento(precio_original, promo["porcentaje"])
            monto_desc = precio_original - precio_con_desc
        else:
            precio_con_desc, porcentaje, monto_desc = precio_original, None, 0.0

        producto.update({
            "precio_original": precio_original, "precio_con_descuento": precio_con_desc,
            "descuento_porcentaje": porcentaje, "descuento_monto": monto_desc, "promo": promo
        })
        resultado.append(producto)
    return resultado

def obtener_ventas_por_mes(cursor, meses=6):
    meses_es = ["Ene", "Feb", "Mar", "Abr", "May", "Jun", "Jul", "Ago", "Sep", "Oct", "Nov", "Dic"]
    hoy = datetime.now()
    labels, valores = [], []

    cursor.execute("""
        SELECT YEAR(fecha) AS anio, MONTH(fecha) AS mes, COALESCE(SUM(total), 0) AS total
        FROM ventas WHERE fecha >= DATE_SUB(CURDATE(), INTERVAL %s MONTH)
        GROUP BY YEAR(fecha), MONTH(fecha)
    """, (meses - 1,))

    resultados = {(fila[0], fila[1]): float(fila[2]) for fila in cursor.fetchall()}

    for i in range(meses - 1, -1, -1):
        mes = hoy.month - i
        anio = hoy.year
        while mes <= 0:
            mes += 12
            anio -= 1
        labels.append(meses_es[mes - 1])
        valores.append(resultados.get((anio, mes), 0))

    return {"labels": labels, "valores": valores}

# ============================================================
# LOGIN Y CONFIG
# ============================================================
@app.route("/")
def inicio():
    return redirect(url_for("dashboard")) if usuario_logueado() else redirect(url_for("login"))

@app.route("/login", methods=["GET", "POST"])
def login():
    if usuario_logueado(): return redirect(url_for("dashboard"))
    if request.method == "POST":
        usuario = request.form.get("usuario", "").strip()
        password = request.form.get("password", "")
        if not usuario or not password:
            flash("Debes ingresar usuario y contraseña.", "error")
            return render_template("login.html")

        cursor = mysql.connection.cursor()
        cursor.execute("SELECT id, nombre, usuario, correo, password, rol FROM usuarios WHERE usuario = %s", (usuario,))
        user = cursor.fetchone()
        cursor.close()

        if user and check_password_hash(user[4], password):
            session.update({"usuario_id": user[0], "nombre": user[1], "usuario": user[2], "correo": user[3], "rol": user[5]})
            flash("Inicio de sesión exitoso.", "success")
            return redirect(url_for("dashboard"))
        flash("Usuario o contraseña incorrectos.", "error")
    return render_template("login.html")

@app.route("/configuracion-inicial", methods=["GET", "POST"])
def configuracion_inicial():
    if request.method == "POST":
        nombre = request.form.get("nombre", "").strip()
        usuario = request.form.get("usuario", "").strip()
        correo = request.form.get("correo", "").strip()
        password = request.form.get("password", "")
        confirmar = request.form.get("confirmar", "")

        if not all([nombre, usuario, correo, password]):
            flash("Todos los campos son obligatorios.", "error")
            return render_template("registro.html", configuracion_inicial=True)
        if password != confirmar:
            flash("Las contraseñas no coinciden.", "error")
            return render_template("registro.html", configuracion_inicial=True)

        password_hash = generate_password_hash(password)
        try:
            cursor = mysql.connection.cursor()
            cursor.execute("SELECT id FROM usuarios WHERE usuario = %s OR correo = %s", (usuario, correo))
            if cursor.fetchone():
                flash("El usuario o correo ya están registrados.", "error")
                return render_template("registro.html", configuracion_inicial=True)
            cursor.execute("INSERT INTO usuarios (nombre, usuario, correo, password, rol) VALUES (%s, %s, %s, %s, 'Administrador')", (nombre, usuario, correo, password_hash))
            mysql.connection.commit()
            cursor.close()
            flash("Usuario administrador creado correctamente.", "success")
            return redirect(url_for("login"))
        except Exception as e:
            mysql.connection.rollback()
            flash("No se pudo crear el usuario.", "error")
    return render_template("registro.html", configuracion_inicial=True)

@app.route("/logout")
def logout():
    session.clear()
    flash("Sesión cerrada correctamente.", "success")
    return redirect(url_for("login"))

# ============================================================
# EMPLEADOS
# ============================================================
@app.route("/empleados")
@admin_required
def empleados():
    cursor = mysql.connection.cursor(DictCursor)
    cursor.execute("SELECT id, nombre, usuario, correo, rol, created_at FROM usuarios WHERE rol = 'Empleado' ORDER BY id DESC")
    empleados = cursor.fetchall()
    cursor.close()
    return render_template("empleados/lista.html", empleados=empleados)

@app.route("/empleados/nuevo")
@admin_required
def nuevo_empleado():
    return render_template("empleados/formulario.html", empleado=None)

@app.route("/empleados/guardar", methods=["POST"])
@admin_required
def guardar_empleado():
    nombre, usuario, correo = request.form.get("nombre", "").strip(), request.form.get("usuario", "").strip(), request.form.get("correo", "").strip()
    password, confirmar = request.form.get("password", ""), request.form.get("confirmar", "")

    if not all([nombre, usuario, correo, password]): flash("Todos los campos son obligatorios.", "error"); return redirect(url_for("nuevo_empleado"))
    if len(password) < 6: flash("La contraseña debe tener mínimo 6 caracteres.", "error"); return redirect(url_for("nuevo_empleado"))
    if password != confirmar: flash("Las contraseñas no coinciden.", "error"); return redirect(url_for("nuevo_empleado"))

    cursor = mysql.connection.cursor()
    try:
        cursor.execute("SELECT id FROM usuarios WHERE usuario = %s OR correo = %s", (usuario, correo))
        if cursor.fetchone(): flash("El usuario o correo ya están registrados.", "error"); return redirect(url_for("nuevo_empleado"))
        cursor.execute("INSERT INTO usuarios (nombre, usuario, correo, password, rol) VALUES (%s, %s, %s, %s, 'Empleado')", (nombre, usuario, correo, generate_password_hash(password)))
        mysql.connection.commit()
        flash("Empleado registrado correctamente.", "success")
    except Exception:
        mysql.connection.rollback()
        flash("No fue posible registrar el empleado.", "error")
    finally:
        cursor.close()
    return redirect(url_for("empleados"))

@app.route("/empleados/editar/<int:id>")
@admin_required
def editar_empleado(id):
    cursor = mysql.connection.cursor(DictCursor)
    cursor.execute("SELECT id, nombre, usuario, correo, rol FROM usuarios WHERE id = %s", (id,))
    empleado = cursor.fetchone()
    cursor.close()
    if not empleado: flash("El usuario no existe.", "error"); return redirect(url_for("empleados"))
    return render_template("empleados/formulario.html", empleado=empleado)

@app.route("/empleados/actualizar/<int:id>", methods=["POST"])
@admin_required
def actualizar_empleado(id):
    nombre, correo, password = request.form.get("nombre", "").strip(), request.form.get("correo", "").strip(), request.form.get("password", "")
    if not nombre or not correo: flash("El nombre y correo son obligatorios.", "error"); return redirect(url_for("editar_empleado", id=id))
    
    cursor = mysql.connection.cursor()
    try:
        if password:
            if len(password) < 6: flash("La contraseña debe tener mínimo 6 caracteres.", "error"); return redirect(url_for("editar_empleado", id=id))
            cursor.execute("UPDATE usuarios SET nombre = %s, correo = %s, password = %s WHERE id = %s", (nombre, correo, generate_password_hash(password), id))
        else:
            cursor.execute("UPDATE usuarios SET nombre = %s, correo = %s WHERE id = %s", (nombre, correo, id))
        mysql.connection.commit()
        flash("Usuario actualizado correctamente.", "success")
    except Exception:
        mysql.connection.rollback()
        flash("No fue posible actualizar el usuario.", "error")
    finally:
        cursor.close()
    return redirect(url_for("empleados"))

@app.route("/empleados/eliminar/<int:id>", methods=["POST"])
@admin_required
def eliminar_empleado(id):
    if id == session.get("usuario_id"): flash("No puedes eliminar tu propio usuario.", "error"); return redirect(url_for("empleados"))
    cursor = mysql.connection.cursor()
    try:
        cursor.execute("DELETE FROM usuarios WHERE id = %s", (id,))
        mysql.connection.commit()
        flash("Empleado eliminado correctamente.", "success")
    except Exception:
        mysql.connection.rollback()
        flash("No fue posible eliminar el empleado.", "error")
    finally:
        cursor.close()
    return redirect(url_for("empleados"))

# ============================================================
# DASHBOARD
# ============================================================
@app.route("/dashboard")
@login_required
def dashboard():
    cursor = mysql.connection.cursor()
    cursor.execute("SELECT COUNT(*) FROM productos WHERE activo = TRUE"); total_productos = cursor.fetchone()[0]
    cursor.execute("SELECT COUNT(*) FROM clientes"); total_clientes = cursor.fetchone()[0]
    cursor.execute("SELECT COUNT(*) FROM proveedores"); total_proveedores = cursor.fetchone()[0]
    cursor.execute("SELECT COUNT(*) FROM productos WHERE activo = TRUE AND stock <= stock_minimo"); stock_bajo = cursor.fetchone()[0]
    cursor.execute("SELECT COUNT(*) FROM pedidos WHERE estado IN ('pendiente', 'confirmado', 'en_preparacion')"); pedidos_pendientes = cursor.fetchone()[0]
    cursor.execute("SELECT COUNT(*) FROM ventas"); total_ventas = cursor.fetchone()[0]
    cursor.execute("SELECT COALESCE(SUM(total), 0) FROM ventas"); dinero_vendido = cursor.fetchone()[0]
    ventas_meses = obtener_ventas_por_mes(cursor, meses=6)
    cursor.close()
    return render_template("dashboard.html", total_productos=total_productos, total_clientes=total_clientes, total_proveedores=total_proveedores, stock_bajo=stock_bajo, pedidos_pendientes=pedidos_pendientes, total_ventas=total_ventas, dinero_vendido=dinero_vendido, ventas_meses=ventas_meses)

# ============================================================
# CATEGORÍAS
# ============================================================
@app.route("/categorias", methods=["GET", "POST"])
@login_required
def categorias():
    if request.method == "POST":
        if not es_administrador(): flash("Solo el administrador puede crear categorías.", "error"); return redirect(url_for("categorias"))
        nombre = request.form.get("nombre", "").strip()
        if not nombre: flash("Debes ingresar el nombre.", "error"); return redirect(url_for("categorias"))
        try:
            cursor = mysql.connection.cursor()
            cursor.execute("INSERT INTO categorias (nombre) VALUES (%s)", (nombre,))
            mysql.connection.commit()
            cursor.close()
            flash("Categoría creada correctamente.", "success")
        except Exception:
            mysql.connection.rollback()
            flash("No se pudo crear. Es posible que ya exista.", "error")
        return redirect(url_for("categorias"))

    cursor = mysql.connection.cursor(DictCursor)
    cursor.execute("SELECT c.id, c.nombre, COUNT(p.id) AS cantidad_productos FROM categorias c LEFT JOIN productos p ON p.categoria_id = c.id AND p.activo = TRUE GROUP BY c.id, c.nombre ORDER BY c.nombre")
    categorias_lista = cursor.fetchall()
    cursor.close()
    return render_template("categorias/lista.html", categorias=categorias_lista)

@app.route("/categorias/eliminar/<int:id>", methods=["POST"])
@admin_required
def eliminar_categoria(id):
    try:
        cursor = mysql.connection.cursor()
        cursor.execute("DELETE FROM categorias WHERE id = %s", (id,))
        mysql.connection.commit()
        cursor.close()
        flash("Categoría eliminada correctamente.", "success")
    except Exception:
        mysql.connection.rollback()
        flash("No se puede eliminar, tiene productos asociados.", "error")
    return redirect(url_for("categorias"))

# ============================================================
# PRODUCTOS
# ============================================================
@app.route("/productos")
@login_required
def productos():
    categoria_id = request.args.get("categoria", type=int)
    busqueda = request.args.get("buscar", "").strip()
    cursor = mysql.connection.cursor(DictCursor)

    if not categoria_id:
        cursor.execute("SELECT c.id, c.nombre, COUNT(p.id) AS cantidad_productos FROM categorias c LEFT JOIN productos p ON p.categoria_id = c.id AND p.activo = TRUE GROUP BY c.id, c.nombre ORDER BY c.nombre")
        categorias_lista = cursor.fetchall()
        cursor.close()

        iconos = {"muebles": "bi-lamp-fill", "comedores": "bi-cup-hot-fill", "base camas": "bi-box-fill", "colchones": "bi-moon-stars-fill", "closets": "bi-door-closed-fill", "salas": "bi-tv-fill"}
        colores = {"muebles": "cat-muebles", "comedores": "cat-comedores", "base camas": "cat-base-camas", "colchones": "cat-colchones", "closets": "cat-closets", "salas": "cat-salas"}

        for cat in categorias_lista:
            nombre_lower = cat["nombre"].strip().lower()
            cat["icono"] = iconos.get(nombre_lower, "bi-tag-fill")
            cat["color_class"] = colores.get(nombre_lower, "cat-default")

        return render_template("productos/lista.html", categorias=categorias_lista, categoria_actual=None, productos=[], busqueda="")

    cursor.execute("SELECT id, nombre FROM categorias WHERE id = %s", (categoria_id,))
    categoria_actual = cursor.fetchone()
    if not categoria_actual:
        cursor.close()
        flash("La categoría no existe.", "error")
        return redirect(url_for("productos"))

    consulta = """
        SELECT p.id, p.codigo, p.nombre, p.material, p.color, p.largo, p.ancho, p.alto, p.precio, p.stock, p.stock_minimo, p.descripcion, p.imagen, p.categoria_id, c.nombre AS categoria, COALESCE(pr.empresa, 'Sin proveedor') AS proveedor
        FROM productos p INNER JOIN categorias c ON p.categoria_id = c.id LEFT JOIN proveedores pr ON p.proveedor_id = pr.id
        WHERE p.activo = TRUE AND p.categoria_id = %s
    """
    parametros = [categoria_id]

    if busqueda:
        texto = f"%{busqueda}%"
        consulta += " AND (p.codigo LIKE %s OR p.nombre LIKE %s OR p.material LIKE %s OR p.color LIKE %s)"
        parametros.extend([texto, texto, texto, texto])

    consulta += " ORDER BY p.id DESC"
    cursor.execute(consulta, parametros)
    productos_lista = enriquecer_productos_con_promos(cursor, cursor.fetchall())
    cursor.close()
    return render_template("productos/lista.html", categorias=[], categoria_actual=categoria_actual, productos=productos_lista, busqueda=busqueda)

@app.route("/productos/nuevo")
@admin_required
def nuevo_producto():
    cursor = mysql.connection.cursor(DictCursor)
    cursor.execute("SELECT id, nombre FROM categorias ORDER BY nombre")
    categorias_lista = cursor.fetchall()
    cursor.execute("SELECT id, empresa FROM proveedores ORDER BY empresa")
    proveedores_lista = cursor.fetchall()
    cursor.close()
    return render_template("productos/formulario.html", producto=None, categorias=categorias_lista, proveedores=proveedores_lista, modo="nuevo")

@app.route("/productos/guardar", methods=["POST"])
@admin_required
def guardar_producto():
    codigo, nombre, categoria_id = request.form.get("codigo", "").strip(), request.form.get("nombre", "").strip(), request.form.get("categoria_id", "")
    proveedor_id, material, color = request.form.get("proveedor_id", ""), request.form.get("material", "").strip(), request.form.get("color", "").strip()
    largo_raw, ancho_raw, alto_raw = request.form.get("largo", "").strip(), request.form.get("ancho", "").strip(), request.form.get("alto", "").strip()
    precio_raw, stock_raw, stock_minimo_raw = request.form.get("precio", "").strip(), request.form.get("stock", "").strip(), request.form.get("stock_minimo", "").strip()
    descripcion, archivo = request.form.get("descripcion", "").strip(), request.files.get("imagen")

    if not codigo or not nombre or not categoria_id:
        flash("Código, nombre y categoría son obligatorios.", "error")
        return redirect(url_for("nuevo_producto"))

    try:
        categoria_id = int(categoria_id)
        proveedor_id = int(proveedor_id) if proveedor_id else None
        largo, ancho, alto = (float(largo_raw) if largo_raw else None, float(ancho_raw) if ancho_raw else None, float(alto_raw) if alto_raw else None)
        precio, stock, stock_minimo = (float(precio_raw) if precio_raw else 0, int(stock_raw) if stock_raw else 0, int(stock_minimo_raw) if stock_minimo_raw else 1)
    except ValueError:
        flash("Verifica que los valores numéricos sean correctos.", "error")
        return redirect(url_for("nuevo_producto"))

    if precio < 0 or stock < 0 or stock_minimo < 0:
        flash("Precio y stock no pueden ser negativos.", "error")
        return redirect(url_for("nuevo_producto"))
    if stock <= stock_minimo:
        flash("El Stock Actual debe ser mayor al Stock Mínimo.", "error")
        return redirect(url_for("nuevo_producto"))
    for medida, valor in [("largo", largo), ("ancho", ancho), ("alto", alto)]:
        if valor is not None and valor <= 0: flash(f"El {medida} debe ser mayor que cero.", "error"); return redirect(url_for("nuevo_producto"))

    nombre_imagen = None
    if archivo and archivo.filename:
        if not extension_permitida(archivo.filename): flash("Formato de imagen no permitido.", "error"); return redirect(url_for("nuevo_producto"))
        nombre_imagen = guardar_imagen(archivo)

    try:
        cursor = mysql.connection.cursor()
        cursor.execute("""
            INSERT INTO productos (codigo, nombre, categoria_id, proveedor_id, material, color, largo, ancho, alto, precio, stock, stock_minimo, descripcion, imagen)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
        """, (codigo, nombre, categoria_id, proveedor_id, material, color, largo, ancho, alto, precio, stock, stock_minimo, descripcion, nombre_imagen))
        mysql.connection.commit()
        cursor.close()
        flash("Producto registrado correctamente.", "success")
        return redirect(url_for("productos"))
    except Exception:
        mysql.connection.rollback()
        flash("No se pudo registrar. Verifica que el código no esté repetido.", "error")
        return redirect(url_for("nuevo_producto"))

@app.route("/productos/editar/<int:id>", methods=["GET", "POST"])
@admin_required
def editar_producto(id):
    cursor = mysql.connection.cursor(DictCursor)
    if request.method == "GET":
        cursor.execute("SELECT * FROM productos WHERE id = %s AND activo = TRUE", (id,))
        producto = cursor.fetchone()
        if not producto: cursor.close(); flash("El producto no existe.", "error"); return redirect(url_for("productos"))
        cursor.execute("SELECT id, nombre FROM categorias ORDER BY nombre"); categorias_lista = cursor.fetchall()
        cursor.execute("SELECT id, empresa FROM proveedores ORDER BY empresa"); proveedores_lista = cursor.fetchall()
        cursor.close()
        return render_template("productos/formulario.html", producto=producto, categorias=categorias_lista, proveedores=proveedores_lista, modo="editar")

    codigo, nombre, categoria_id = request.form.get("codigo", "").strip(), request.form.get("nombre", "").strip(), request.form.get("categoria_id", "")
    proveedor_id, material, color = request.form.get("proveedor_id", ""), request.form.get("material", "").strip(), request.form.get("color", "").strip()
    largo_raw, ancho_raw, alto_raw = request.form.get("largo", "").strip(), request.form.get("ancho", "").strip(), request.form.get("alto", "").strip()
    precio_raw, stock_raw, stock_minimo_raw = request.form.get("precio", "").strip(), request.form.get("stock", "").strip(), request.form.get("stock_minimo", "").strip()
    descripcion, archivo = request.form.get("descripcion", "").strip(), request.files.get("imagen")

    if not codigo or not nombre or not categoria_id: cursor.close(); flash("Código, nombre y categoría son obligatorios.", "error"); return redirect(url_for("editar_producto", id=id))

    try:
        categoria_id = int(categoria_id)
        proveedor_id = int(proveedor_id) if proveedor_id else None
        largo, ancho, alto = (float(largo_raw) if largo_raw else None, float(ancho_raw) if ancho_raw else None, float(alto_raw) if alto_raw else None)
        precio, stock, stock_minimo = (float(precio_raw) if precio_raw else 0, int(stock_raw) if stock_raw else 0, int(stock_minimo_raw) if stock_minimo_raw else 1)
    except ValueError:
        cursor.close(); flash("Verifica que los valores numéricos sean correctos.", "error"); return redirect(url_for("editar_producto", id=id))

    if precio < 0 or stock < 0 or stock_minimo < 0: cursor.close(); flash("Precio y stock no pueden ser negativos.", "error"); return redirect(url_for("editar_producto", id=id))

    cursor.execute("SELECT imagen FROM productos WHERE id = %s", (id,))
    producto_actual = cursor.fetchone()
    imagen_final = producto_actual["imagen"] if producto_actual else None

    if archivo and archivo.filename:
        if not extension_permitida(archivo.filename): cursor.close(); flash("Formato de imagen no permitido.", "error"); return redirect(url_for("editar_producto", id=id))
        imagen_nueva = guardar_imagen(archivo)
        if imagen_nueva: imagen_final = imagen_nueva

    try:
        cursor.execute("""
            UPDATE productos SET codigo = %s, nombre = %s, categoria_id = %s, proveedor_id = %s, material = %s, color = %s, largo = %s, ancho = %s, alto = %s, precio = %s, stock = %s, stock_minimo = %s, descripcion = %s, imagen = %s WHERE id = %s
        """, (codigo, nombre, categoria_id, proveedor_id, material, color, largo, ancho, alto, precio, stock, stock_minimo, descripcion, imagen_final, id))
        mysql.connection.commit()
        cursor.close()
        flash("Producto actualizado correctamente.", "success")
        return redirect(url_for("productos"))
    except Exception:
        mysql.connection.rollback()
        cursor.close()
        flash("No se pudo actualizar el producto.", "error")
        return redirect(url_for("editar_producto", id=id))

@app.route("/productos/desactivar/<int:id>", methods=["POST"])
@admin_required
def desactivar_producto(id):
    try:
        cursor = mysql.connection.cursor()
        cursor.execute("UPDATE productos SET activo = FALSE WHERE id = %s", (id,))
        mysql.connection.commit()
        cursor.close()
        flash("Producto retirado del catálogo correctamente.", "success")
    except Exception:
        mysql.connection.rollback()
        flash("No se pudo retirar el producto.", "error")
    return redirect(url_for("productos"))

# ============================================================
# INVENTARIO
# ============================================================
INVENTARIO_POR_PAGINA = 10

def numeros_de_pagina(actual, total):
    """Páginas a mostrar en la barra, con None donde hay saltos (ej.: 1 … 4 5 6 … 12)."""
    if total <= 7:
        return list(range(1, total + 1))
    paginas = {1, total, actual - 1, actual, actual + 1}
    if actual <= 3:
        paginas |= {2, 3, 4}
    if actual >= total - 2:
        paginas |= {total - 3, total - 2, total - 1}
    lista, previa = [], 0
    for n in sorted(p for p in paginas if 1 <= p <= total):
        if n - previa > 1:
            lista.append(None)
        lista.append(n)
        previa = n
    return lista

@app.route("/inventario")
@login_required
def inventario():
    filtro = request.args.get("filtro", "todos")
    if filtro not in {"todos", "disponible", "bajo", "agotado"}:
        filtro = "todos"
    categoria_id = request.args.get("categoria", type=int)
    pagina = max(request.args.get("pagina", 1, type=int) or 1, 1)

    condicion_estado = {
        "bajo": " AND p.stock > 0 AND p.stock <= p.stock_minimo",
        "agotado": " AND p.stock = 0",
        "disponible": " AND p.stock > p.stock_minimo",
    }.get(filtro, "")

    cursor = mysql.connection.cursor(DictCursor)

    # Tarjetas de arriba: totales de todo el inventario
    cursor.execute("""
        SELECT COUNT(*) AS total, SUM(CASE WHEN stock = 0 THEN 1 ELSE 0 END) AS agotados,
               SUM(CASE WHEN stock > 0 AND stock <= stock_minimo THEN 1 ELSE 0 END) AS bajo,
               SUM(CASE WHEN stock > stock_minimo THEN 1 ELSE 0 END) AS disponibles,
               COALESCE(SUM(precio * stock), 0) AS valor_total
        FROM productos WHERE activo = TRUE
    """)
    stats = cursor.fetchone()

    # Pestañas de categorías (cantidad según el estado elegido)
    cursor.execute(
        "SELECT c.id, c.nombre, COUNT(p.id) AS cantidad FROM categorias c "
        "LEFT JOIN productos p ON p.categoria_id = c.id AND p.activo = TRUE" + condicion_estado +
        " GROUP BY c.id, c.nombre ORDER BY c.nombre"
    )
    categorias_lista = cursor.fetchall()
    categoria_actual = next((c for c in categorias_lista if c["id"] == categoria_id), None)
    if not categoria_actual:
        categoria_id = None

    condicion_categoria, params_categoria = (" AND p.categoria_id = %s", [categoria_id]) if categoria_id else ("", [])

    # Contadores de los filtros de estado (dentro de la categoría elegida)
    cursor.execute("""
        SELECT COUNT(*) AS total, SUM(CASE WHEN p.stock = 0 THEN 1 ELSE 0 END) AS agotados,
               SUM(CASE WHEN p.stock > 0 AND p.stock <= p.stock_minimo THEN 1 ELSE 0 END) AS bajo,
               SUM(CASE WHEN p.stock > p.stock_minimo THEN 1 ELSE 0 END) AS disponibles
        FROM productos p WHERE p.activo = TRUE""" + condicion_categoria, params_categoria)
    conteos = cursor.fetchone()

    # Lista paginada
    desde_where = " FROM productos p INNER JOIN categorias c ON p.categoria_id = c.id WHERE p.activo = TRUE" + condicion_estado + condicion_categoria
    cursor.execute("SELECT COUNT(*) AS n" + desde_where, params_categoria)
    total_filtrado = cursor.fetchone()["n"] or 0
    total_paginas = max(math.ceil(total_filtrado / INVENTARIO_POR_PAGINA), 1)
    pagina = min(pagina, total_paginas)

    cursor.execute(
        "SELECT p.id, p.codigo, p.nombre, p.stock, p.stock_minimo, p.precio, c.nombre AS categoria" + desde_where +
        " ORDER BY p.stock ASC, p.nombre ASC, p.id ASC LIMIT %s OFFSET %s",
        params_categoria + [INVENTARIO_POR_PAGINA, (pagina - 1) * INVENTARIO_POR_PAGINA]
    )
    inventario_lista = cursor.fetchall()
    cursor.close()

    return render_template(
        "inventario/lista.html",
        inventario=inventario_lista, filtro=filtro,
        total_productos=stats["total"] or 0, total_disponibles=int(stats["disponibles"] or 0),
        total_bajo=int(stats["bajo"] or 0), total_agotados=int(stats["agotados"] or 0),
        valor_inventario=float(stats["valor_total"] or 0),
        categorias=categorias_lista, categoria_id=categoria_id, categoria_actual=categoria_actual,
        conteo_todos=conteos["total"] or 0, conteo_disponibles=int(conteos["disponibles"] or 0),
        conteo_bajo=int(conteos["bajo"] or 0), conteo_agotados=int(conteos["agotados"] or 0),
        pagina=pagina, total_paginas=total_paginas, total_filtrado=total_filtrado,
        mostrando_desde=(pagina - 1) * INVENTARIO_POR_PAGINA + 1 if total_filtrado else 0,
        mostrando_hasta=min(pagina * INVENTARIO_POR_PAGINA, total_filtrado),
        paginas=numeros_de_pagina(pagina, total_paginas), por_pagina=INVENTARIO_POR_PAGINA
    )

# ============================================================
# CLIENTES
# ============================================================
import math  # ponlo arriba del archivo, junto a los demás imports

@app.route("/clientes")
@login_required
def clientes():
    busqueda = request.args.get("buscar", "").strip()
    pagina = request.args.get("pagina", 1, type=int)
    por_pagina = 10

    cursor = mysql.connection.cursor(DictCursor)
    base_query = """
        SELECT c.id, c.telefono, c.nombre, c.correo, c.direccion,
            CASE WHEN EXISTS (SELECT 1 FROM pedidos p WHERE p.cliente_id = c.id) OR EXISTS (SELECT 1 FROM ventas v WHERE v.cliente_id = c.id) THEN FALSE ELSE TRUE END AS puede_eliminar
        FROM clientes c
    """
    if busqueda:
        texto = f"%{busqueda}%"
        cursor.execute(base_query + " WHERE c.telefono LIKE %s OR c.nombre LIKE %s OR c.correo LIKE %s OR c.direccion LIKE %s ORDER BY c.id DESC", (texto, texto, texto, texto))
    else:
        cursor.execute(base_query + " ORDER BY c.id DESC")
    clientes_lista = cursor.fetchall()
    cursor.close()

    # Paginación
    total_paginas = max(1, math.ceil(len(clientes_lista) / por_pagina))
    pagina = max(1, min(pagina, total_paginas))
    inicio = (pagina - 1) * por_pagina
    clientes_pagina = clientes_lista[inicio:inicio + por_pagina]

    return render_template(
        "clientes/lista.html",
        clientes=clientes_pagina,
        busqueda=busqueda,
        pagina=pagina,
        total_paginas=total_paginas,
    )
@app.route("/clientes/nuevo")
@login_required
def nuevo_cliente(): return render_template("clientes/formulario.html", cliente=None, modo="nuevo")

@app.route("/clientes/guardar", methods=["POST"])
@login_required
def guardar_cliente():
    telefono, nombre, correo, direccion = request.form.get("telefono", "").strip(), request.form.get("nombre", "").strip(), request.form.get("correo", "").strip(), request.form.get("direccion", "").strip()
    if not telefono or not nombre: flash("Teléfono y nombre son obligatorios.", "error"); return redirect(url_for("nuevo_cliente"))
    try:
        cursor = mysql.connection.cursor()
        cursor.execute("INSERT INTO clientes (telefono, nombre, correo, direccion) VALUES (%s, %s, %s, %s)", (telefono, nombre, correo, direccion))
        mysql.connection.commit(); cursor.close()
        flash("Cliente registrado correctamente.", "success"); return redirect(url_for("clientes"))
    except Exception:
        mysql.connection.rollback(); flash("No se pudo registrar el cliente.", "error"); return redirect(url_for("nuevo_cliente"))

@app.route("/clientes/editar/<int:id>", methods=["GET", "POST"])
@login_required
def editar_cliente(id):
    cursor = mysql.connection.cursor(DictCursor)
    if request.method == "GET":
        cursor.execute("SELECT * FROM clientes WHERE id = %s", (id,))
        cliente = cursor.fetchone()
        cursor.close()
        if not cliente: flash("El cliente no existe.", "error"); return redirect(url_for("clientes"))
        return render_template("clientes/formulario.html", cliente=cliente, modo="editar")

    telefono, nombre, correo, direccion = request.form.get("telefono", "").strip(), request.form.get("nombre", "").strip(), request.form.get("correo", "").strip(), request.form.get("direccion", "").strip()
    if not telefono or not nombre: cursor.close(); flash("Teléfono y nombre son obligatorios.", "error"); return redirect(url_for("editar_cliente", id=id))
    try:
        cursor.execute("UPDATE clientes SET telefono = %s, nombre = %s, correo = %s, direccion = %s WHERE id = %s", (telefono, nombre, correo, direccion, id))
        mysql.connection.commit(); cursor.close()
        flash("Cliente actualizado correctamente.", "success"); return redirect(url_for("clientes"))
    except Exception:
        mysql.connection.rollback(); cursor.close(); flash("No se pudo actualizar el cliente.", "error"); return redirect(url_for("editar_cliente", id=id))

@app.route("/clientes/eliminar/<int:id>", methods=["POST"])
@login_required
def eliminar_cliente(id):
    try:
        cursor = mysql.connection.cursor()
        cursor.execute("SELECT COUNT(*) FROM pedidos WHERE cliente_id = %s", (id,)); pedidos = cursor.fetchone()[0]
        cursor.execute("SELECT COUNT(*) FROM ventas WHERE cliente_id = %s", (id,)); ventas = cursor.fetchone()[0]
        if pedidos > 0 or ventas > 0: cursor.close(); flash("No se puede eliminar, tiene pedidos o ventas.", "error"); return redirect(url_for("clientes"))
        cursor.execute("DELETE FROM clientes WHERE id = %s", (id,))
        mysql.connection.commit(); cursor.close()
        flash("Cliente eliminado correctamente.", "success")
    except Exception:
        mysql.connection.rollback(); flash("No se pudo eliminar el cliente.", "error")
    return redirect(url_for("clientes"))

# ============================================================
# PROVEEDORES
# ============================================================
@app.route("/proveedores")
@login_required
def proveedores():
    busqueda = request.args.get("buscar", "").strip()
    cursor = mysql.connection.cursor(DictCursor)
    base_query = "SELECT pr.id, pr.empresa, pr.contacto, pr.telefono, pr.correo, pr.direccion, COUNT(p.id) AS cantidad_productos FROM proveedores pr LEFT JOIN productos p ON p.proveedor_id = pr.id AND p.activo = TRUE"
    if busqueda:
        texto = f"%{busqueda}%"
        cursor.execute(base_query + " WHERE pr.empresa LIKE %s OR pr.contacto LIKE %s OR pr.telefono LIKE %s OR pr.correo LIKE %s GROUP BY pr.id, pr.empresa, pr.contacto, pr.telefono, pr.correo, pr.direccion ORDER BY pr.id DESC", (texto, texto, texto, texto))
    else:
        cursor.execute(base_query + " GROUP BY pr.id, pr.empresa, pr.contacto, pr.telefono, pr.correo, pr.direccion ORDER BY pr.id DESC")
    proveedores_lista = cursor.fetchall()
    cursor.close()
    return render_template("proveedores/lista.html", proveedores=proveedores_lista, busqueda=busqueda)

@app.route("/proveedores/nuevo")
@admin_required
def nuevo_proveedor(): return render_template("proveedores/formulario.html", proveedor=None, modo="nuevo")

@app.route("/proveedores/guardar", methods=["POST"])
@admin_required
def guardar_proveedor():
    empresa, contacto, telefono, correo, direccion = request.form.get("empresa", "").strip(), request.form.get("contacto", "").strip(), request.form.get("telefono", "").strip(), request.form.get("correo", "").strip(), request.form.get("direccion", "").strip()
    if not empresa: flash("El nombre de la empresa es obligatorio.", "error"); return redirect(url_for("nuevo_proveedor"))
    try:
        cursor = mysql.connection.cursor()
        cursor.execute("INSERT INTO proveedores (empresa, contacto, telefono, correo, direccion) VALUES (%s, %s, %s, %s, %s)", (empresa, contacto, telefono, correo, direccion))
        mysql.connection.commit(); cursor.close()
        flash("Proveedor registrado correctamente.", "success"); return redirect(url_for("proveedores"))
    except Exception:
        mysql.connection.rollback(); flash("No se pudo registrar el proveedor.", "error"); return redirect(url_for("nuevo_proveedor"))

@app.route("/proveedores/editar/<int:id>", methods=["GET", "POST"])
@admin_required
def editar_proveedor(id):
    cursor = mysql.connection.cursor(DictCursor)
    if request.method == "GET":
        cursor.execute("SELECT * FROM proveedores WHERE id = %s", (id,))
        proveedor = cursor.fetchone(); cursor.close()
        if not proveedor: flash("El proveedor no existe.", "error"); return redirect(url_for("proveedores"))
        return render_template("proveedores/formulario.html", proveedor=proveedor, modo="editar")

    empresa, contacto, telefono, correo, direccion = request.form.get("empresa", "").strip(), request.form.get("contacto", "").strip(), request.form.get("telefono", "").strip(), request.form.get("correo", "").strip(), request.form.get("direccion", "").strip()
    if not empresa: cursor.close(); flash("El nombre de la empresa es obligatorio.", "error"); return redirect(url_for("editar_proveedor", id=id))
    try:
        cursor.execute("UPDATE proveedores SET empresa = %s, contacto = %s, telefono = %s, correo = %s, direccion = %s WHERE id = %s", (empresa, contacto, telefono, correo, direccion, id))
        mysql.connection.commit(); cursor.close()
        flash("Proveedor actualizado correctamente.", "success"); return redirect(url_for("proveedores"))
    except Exception:
        mysql.connection.rollback(); cursor.close(); flash("No se pudo actualizar el proveedor.", "error"); return redirect(url_for("editar_proveedor", id=id))

@app.route("/proveedores/eliminar/<int:id>", methods=["POST"])
@admin_required
def eliminar_proveedor(id):
    try:
        cursor = mysql.connection.cursor()
        cursor.execute("SELECT COUNT(*) FROM productos WHERE proveedor_id = %s", (id,))
        if cursor.fetchone()[0] > 0: cursor.close(); flash("No se puede eliminar, tiene productos asociados.", "error"); return redirect(url_for("proveedores"))
        cursor.execute("DELETE FROM proveedores WHERE id = %s", (id,))
        mysql.connection.commit(); cursor.close()
        flash("Proveedor eliminado correctamente.", "success")
    except Exception:
        mysql.connection.rollback(); flash("No se pudo eliminar el proveedor.", "error")
    return redirect(url_for("proveedores"))

# ============================================================
# PROMOCIONES
# ============================================================
@app.route("/promociones")
@login_required
def promociones():
    filtro = request.args.get("filtro", "todas")
    cursor = mysql.connection.cursor(DictCursor)
    consulta = """
        SELECT pr.id, pr.producto_id, pr.categoria_id, pr.porcentaje, pr.fecha_inicio, pr.fecha_fin, pr.activo, pr.descripcion, pr.created_at, p.nombre AS producto, p.codigo AS producto_codigo, c.nombre AS categoria,
               CASE WHEN pr.activo = FALSE THEN 'inactiva' WHEN NOW() < pr.fecha_inicio THEN 'programada' WHEN NOW() BETWEEN pr.fecha_inicio AND pr.fecha_fin THEN 'activa' WHEN NOW() > pr.fecha_fin THEN 'expirada' ELSE 'desconocida' END AS estado
        FROM promociones pr LEFT JOIN productos p ON pr.producto_id = p.id LEFT JOIN categorias c ON pr.categoria_id = c.id WHERE 1 = 1
    """
    if filtro == "activas": consulta += " AND pr.activo = TRUE AND NOW() BETWEEN pr.fecha_inicio AND pr.fecha_fin"
    elif filtro == "programadas": consulta += " AND pr.activo = TRUE AND NOW() < pr.fecha_inicio"
    elif filtro == "expiradas": consulta += " AND (pr.activo = FALSE OR NOW() > pr.fecha_fin)"
    consulta += " ORDER BY pr.id DESC"
    cursor.execute(consulta)
    promociones_lista = cursor.fetchall()

    cursor.execute("""
        SELECT COUNT(*) AS total, SUM(CASE WHEN activo = TRUE AND NOW() BETWEEN fecha_inicio AND fecha_fin THEN 1 ELSE 0 END) AS activas,
               SUM(CASE WHEN activo = TRUE AND NOW() < fecha_inicio THEN 1 ELSE 0 END) AS programadas, SUM(CASE WHEN activo = FALSE OR NOW() > fecha_fin THEN 1 ELSE 0 END) AS expiradas
        FROM promociones
    """)
    stats = cursor.fetchone(); cursor.close()
    return render_template("promociones/lista.html", promociones=promociones_lista, filtro=filtro, total_promociones=stats["total"] or 0, total_activas=int(stats["activas"] or 0), total_programadas=int(stats["programadas"] or 0), total_expiradas=int(stats["expiradas"] or 0))

@app.route("/promociones/nueva")
@admin_required
def nueva_promocion():
    cursor = mysql.connection.cursor(DictCursor)
    cursor.execute("SELECT id, codigo, nombre, precio FROM productos WHERE activo = TRUE ORDER BY nombre")
    productos_lista = cursor.fetchall()
    cursor.execute("SELECT id, nombre FROM categorias ORDER BY nombre")
    categorias_lista = cursor.fetchall()
    cursor.close()
    return render_template("promociones/formulario.html", promocion=None, productos=productos_lista, categorias=categorias_lista, modo="nueva")

@app.route("/promociones/guardar", methods=["POST"])
@admin_required
def guardar_promocion():
    tipo, producto_id, categoria_id = request.form.get("tipo", ""), request.form.get("producto_id", "").strip(), request.form.get("categoria_id", "").strip()
    porcentaje_raw, fecha_inicio, fecha_fin, descripcion = request.form.get("porcentaje", "").strip(), request.form.get("fecha_inicio", "").strip(), request.form.get("fecha_fin", "").strip(), request.form.get("descripcion", "").strip()

    if tipo not in ("producto", "categoria") or (tipo == "producto" and not producto_id) or (tipo == "categoria" and not categoria_id) or not porcentaje_raw or not fecha_inicio or not fecha_fin:
        flash("Debes llenar todos los campos obligatorios.", "error"); return redirect(url_for("nueva_promocion"))
    try:
        porcentaje = float(porcentaje_raw)
        if porcentaje <= 0 or porcentaje > 100: raise ValueError
    except ValueError:
        flash("El porcentaje debe ser mayor a 0 y menor o igual a 100.", "error"); return redirect(url_for("nueva_promocion"))
    if fecha_fin <= fecha_inicio: flash("La fecha fin debe ser posterior a la fecha inicio.", "error"); return redirect(url_for("nueva_promocion"))

    producto_id_int = int(producto_id) if tipo == "producto" else None
    categoria_id_int = int(categoria_id) if tipo == "categoria" else None
    cursor = mysql.connection.cursor()
    try:
        if tipo == "producto": cursor.execute("UPDATE promociones SET activo = FALSE WHERE producto_id = %s AND activo = TRUE", (producto_id_int,))
        else: cursor.execute("UPDATE promociones SET activo = FALSE WHERE categoria_id = %s AND activo = TRUE", (categoria_id_int,))

        cursor.execute("INSERT INTO promociones (producto_id, categoria_id, porcentaje, fecha_inicio, fecha_fin, descripcion, activo) VALUES (%s, %s, %s, %s, %s, %s, TRUE)", (producto_id_int, categoria_id_int, porcentaje, fecha_inicio, fecha_fin, descripcion))
        mysql.connection.commit(); cursor.close()
        flash("Promoción creada correctamente.", "success"); return redirect(url_for("promociones"))
    except Exception:
        mysql.connection.rollback(); cursor.close(); flash("No se pudo crear la promoción.", "error"); return redirect(url_for("nueva_promocion"))

@app.route("/promociones/editar/<int:id>")
@admin_required
def editar_promocion(id):
    cursor = mysql.connection.cursor(DictCursor)
    cursor.execute("SELECT * FROM promociones WHERE id = %s", (id,))
    promocion = cursor.fetchone()
    if not promocion: cursor.close(); flash("La promoción no existe.", "error"); return redirect(url_for("promociones"))
    cursor.execute("SELECT id, codigo, nombre, precio FROM productos WHERE activo = TRUE ORDER BY nombre"); productos_lista = cursor.fetchall()
    cursor.execute("SELECT id, nombre FROM categorias ORDER BY nombre"); categorias_lista = cursor.fetchall()
    cursor.close()
    return render_template("promociones/formulario.html", promocion=promocion, productos=productos_lista, categorias=categorias_lista, modo="editar")

@app.route("/promociones/actualizar/<int:id>", methods=["POST"])
@admin_required
def actualizar_promocion(id):
    tipo, producto_id, categoria_id = request.form.get("tipo", ""), request.form.get("producto_id", "").strip(), request.form.get("categoria_id", "").strip()
    porcentaje_raw, fecha_inicio, fecha_fin, descripcion = request.form.get("porcentaje", "").strip(), request.form.get("fecha_inicio", "").strip(), request.form.get("fecha_fin", "").strip(), request.form.get("descripcion", "").strip()

    try:
        porcentaje = float(porcentaje_raw)
        if porcentaje <= 0 or porcentaje > 100: raise ValueError
    except ValueError:
        flash("El porcentaje debe estar entre 0 y 100.", "error"); return redirect(url_for("editar_promocion", id=id))
    if fecha_fin <= fecha_inicio: flash("La fecha fin debe ser posterior a la fecha inicio.", "error"); return redirect(url_for("editar_promocion", id=id))

    producto_id_int = int(producto_id) if tipo == "producto" else None
    categoria_id_int = int(categoria_id) if tipo == "categoria" else None
    cursor = mysql.connection.cursor()
    try:
        cursor.execute("UPDATE promociones SET producto_id = %s, categoria_id = %s, porcentaje = %s, fecha_inicio = %s, fecha_fin = %s, descripcion = %s WHERE id = %s", (producto_id_int, categoria_id_int, porcentaje, fecha_inicio, fecha_fin, descripcion, id))
        mysql.connection.commit(); cursor.close()
        flash("Promoción actualizada correctamente.", "success"); return redirect(url_for("promociones"))
    except Exception:
        mysql.connection.rollback(); cursor.close(); flash("No se pudo actualizar la promoción.", "error"); return redirect(url_for("editar_promocion", id=id))

@app.route("/promociones/desactivar/<int:id>", methods=["POST"])
@admin_required
def desactivar_promocion(id):
    cursor = mysql.connection.cursor()
    try:
        cursor.execute("UPDATE promociones SET activo = FALSE WHERE id = %s", (id,))
        mysql.connection.commit(); flash("Promoción desactivada.", "success")
    except Exception:
        mysql.connection.rollback(); flash("No se pudo desactivar la promoción.", "error")
    finally:
        cursor.close()
    return redirect(url_for("promociones"))

@app.route("/promociones/eliminar/<int:id>", methods=["POST"])
@admin_required
def eliminar_promocion(id):
    cursor = mysql.connection.cursor()
    try:
        cursor.execute("DELETE FROM promociones WHERE id = %s", (id,))
        mysql.connection.commit(); flash("Promoción eliminada.", "success")
    except Exception:
        mysql.connection.rollback(); flash("No se pudo eliminar la promoción.", "error")
    finally:
        cursor.close()
    return redirect(url_for("promociones"))

# ============================================================
# PEDIDOS
# ============================================================
@app.route("/pedidos")
@login_required
def pedidos():
    estado = request.args.get("estado", "todos")
    fecha_desde, fecha_hasta = request.args.get("fecha_desde", "").strip(), request.args.get("fecha_hasta", "").strip()
    busqueda = request.args.get("buscar", "").strip()
    cursor = mysql.connection.cursor(DictCursor)

    condiciones, params = [], []
    if fecha_desde: condiciones.append("DATE(p.fecha) >= %s"); params.append(fecha_desde)
    if fecha_hasta: condiciones.append("DATE(p.fecha) <= %s"); params.append(fecha_hasta)
    if busqueda:
        condiciones.append("(c.nombre LIKE %s OR p.id = %s)")
        params.append(f"%{busqueda}%"); params.append(int(busqueda) if busqueda.isdigit() else 0)
    where_clause = ("WHERE " + " AND ".join(condiciones)) if condiciones else ""

    cursor.execute(f"""
        SELECT COUNT(*) AS total, SUM(CASE WHEN p.estado = 'pendiente' THEN 1 ELSE 0 END) AS pendientes,
            SUM(CASE WHEN p.estado = 'confirmado' THEN 1 ELSE 0 END) AS confirmados, SUM(CASE WHEN p.estado = 'en_preparacion' THEN 1 ELSE 0 END) AS en_preparacion,
            SUM(CASE WHEN p.estado = 'entregado' THEN 1 ELSE 0 END) AS entregados, SUM(CASE WHEN p.estado = 'cancelado' THEN 1 ELSE 0 END) AS cancelados,
            COALESCE(SUM(dp_total.total), 0) AS valor_total
        FROM pedidos p INNER JOIN clientes c ON p.cliente_id = c.id
        LEFT JOIN (SELECT pedido_id, SUM(subtotal) AS total FROM detalle_pedidos GROUP BY pedido_id) dp_total ON dp_total.pedido_id = p.id
        {where_clause}
    """, params)
    stats = cursor.fetchone()

    consulta = """
        SELECT p.id, p.fecha, p.fecha_estimada_entrega, p.estado, p.observaciones, c.id AS cliente_id, c.nombre AS cliente, c.telefono, COALESCE(SUM(dp.subtotal), 0) AS total
        FROM pedidos p INNER JOIN clientes c ON p.cliente_id = c.id LEFT JOIN detalle_pedidos dp ON p.id = dp.pedido_id WHERE 1 = 1
    """
    params_list = []
    if estado != "todos": consulta += " AND p.estado = %s"; params_list.append(estado)
    if fecha_desde: consulta += " AND DATE(p.fecha) >= %s"; params_list.append(fecha_desde)
    if fecha_hasta: consulta += " AND DATE(p.fecha) <= %s"; params_list.append(fecha_hasta)
    if busqueda:
        consulta += " AND (c.nombre LIKE %s OR p.id = %s)"
        params_list.append(f"%{busqueda}%"); params_list.append(int(busqueda) if busqueda.isdigit() else 0)

    consulta += " GROUP BY p.id, p.fecha, p.fecha_estimada_entrega, p.estado, p.observaciones, c.id, c.nombre, c.telefono ORDER BY p.id DESC"
    cursor.execute(consulta, params_list)
    pedidos_lista = cursor.fetchall(); cursor.close()

    return render_template("pedidos/lista.html", pedidos=pedidos_lista, estado=estado, fecha_desde=fecha_desde, fecha_hasta=fecha_hasta, busqueda=busqueda, total_pedidos=stats["total"] or 0, pendientes=int(stats["pendientes"] or 0), confirmados=int(stats["confirmados"] or 0), en_preparacion=int(stats["en_preparacion"] or 0), entregados=int(stats["entregados"] or 0), cancelados=int(stats["cancelados"] or 0), valor_total=float(stats["valor_total"] or 0))

@app.route("/pedidos/nuevo")
@login_required
def nuevo_pedido():
    cursor = mysql.connection.cursor(DictCursor)
    cursor.execute("SELECT id, nombre, telefono FROM clientes ORDER BY nombre")
    clientes_lista = cursor.fetchall()
    cursor.execute("SELECT id, codigo, nombre, precio, stock, stock_minimo FROM productos WHERE activo = TRUE AND stock > 0 ORDER BY nombre")
    productos_lista = cursor.fetchall()
    cursor.close()
    return render_template("pedidos/formulario.html", clientes=clientes_lista, productos=productos_lista)

@app.route("/pedidos/guardar", methods=["POST"])
@login_required
def guardar_pedido():
    cliente_id, fecha_estimada = request.form.get("cliente_id", ""), request.form.get("fecha_estimada_entrega", "").strip()
    observaciones, metodo_pago = request.form.get("observaciones", "").strip(), request.form.get("metodo_pago", "Efectivo")
    productos_ids, cantidades = request.form.getlist("producto_id"), request.form.getlist("cantidad")

    if not cliente_id or not productos_ids: flash("Debes seleccionar un cliente y al menos un producto.", "error"); return redirect(url_for("nuevo_pedido"))
    try:
        cliente_id = int(cliente_id)
        productos = [(int(p), int(c)) for p, c in zip(productos_ids, cantidades) if int(c) > 0]
        if not productos: raise ValueError
    except ValueError:
        flash("Verifica los productos y cantidades.", "error"); return redirect(url_for("nuevo_pedido"))

    if metodo_pago not in {"Efectivo", "Transferencia", "Pago Semanal"}:
        flash("Método de pago no válido.", "error"); return redirect(url_for("nuevo_pedido"))

    semanas_pago, abono_semanal = None, None
    if metodo_pago == "Pago Semanal":
        try:
            semanas_pago = int(request.form.get("semanas_pago", ""))
            abono_semanal = Decimal(request.form.get("abono_semanal", "").strip().replace(",", "."))
            if not (1 <= semanas_pago <= 104) or abono_semanal <= 0: raise ValueError
        except (ValueError, InvalidOperation):
            flash("En el pago semanal indica el número de semanas (de 1 a 104) y un abono semanal mayor a cero.", "error"); return redirect(url_for("nuevo_pedido"))

    cursor = mysql.connection.cursor(DictCursor)
    try:
        cursor.execute("SELECT id FROM clientes WHERE id = %s", (cliente_id,))
        if not cursor.fetchone(): raise ValueError("El cliente no existe.")

        cursor.execute("INSERT INTO pedidos (cliente_id, usuario_id, fecha_estimada_entrega, estado, observaciones, metodo_pago, semanas_pago, abono_semanal) VALUES (%s, %s, %s, 'pendiente', %s, %s, %s, %s)", (cliente_id, session.get("usuario_id"), fecha_estimada or None, observaciones, metodo_pago, semanas_pago, abono_semanal))
        pedido_id = cursor.lastrowid

        total_pedido = 0
        for prod_id, cant in productos:
            cursor.execute("SELECT nombre, precio, stock FROM productos WHERE id = %s AND activo = TRUE", (prod_id,))
            producto = cursor.fetchone()
            if not producto: raise ValueError("Uno de los productos no existe.")
            if cant > producto["stock"]: raise ValueError(f"No hay suficiente stock para {producto['nombre']}.")
            cursor.execute("INSERT INTO detalle_pedidos (pedido_id, producto_id, cantidad, precio_unitario, subtotal) VALUES (%s, %s, %s, %s, %s)", (pedido_id, prod_id, cant, producto["precio"], producto["precio"] * cant))
            total_pedido += producto["precio"] * cant

        if metodo_pago == "Pago Semanal" and abono_semanal * semanas_pago < total_pedido:
            minimo = math.ceil(total_pedido / semanas_pago)
            raise ValueError(f"El plan de pago no cubre el total del pedido (${total_pedido:,.0f}). Con {semanas_pago} semanas el abono semanal debe ser de al menos ${minimo:,.0f}.")

        mysql.connection.commit(); flash("Pedido registrado correctamente.", "success"); return redirect(url_for("detalle_pedido", id=pedido_id))
    except Exception as e:
        mysql.connection.rollback(); flash(str(e), "error"); return redirect(url_for("nuevo_pedido"))
    finally: cursor.close()

@app.route("/pedidos/detalle/<int:id>")
@login_required
def detalle_pedido(id):
    cursor = mysql.connection.cursor(DictCursor)
    cursor.execute("SELECT p.id, p.fecha, p.fecha_estimada_entrega, p.estado, p.observaciones, p.metodo_pago, p.semanas_pago, p.abono_semanal, c.nombre AS cliente, c.telefono, c.correo, c.direccion FROM pedidos p INNER JOIN clientes c ON p.cliente_id = c.id WHERE p.id = %s", (id,))
    pedido = cursor.fetchone()
    if not pedido: cursor.close(); flash("El pedido no existe.", "error"); return redirect(url_for("pedidos"))
    cursor.execute("SELECT dp.id, dp.cantidad, dp.precio_unitario, dp.subtotal, pr.codigo, pr.nombre FROM detalle_pedidos dp INNER JOIN productos pr ON dp.producto_id = pr.id WHERE dp.pedido_id = %s ORDER BY dp.id", (id,))
    detalles = cursor.fetchall(); cursor.close()
    return render_template("pedidos/detalle.html", pedido=pedido, detalles=detalles, total=sum(d["subtotal"] for d in detalles))

@app.route("/pedidos/estado/<int:id>", methods=["POST"])
@login_required
def cambiar_estado_pedido(id):
    nuevo_estado = request.form.get("estado", "")
    if nuevo_estado not in {"pendiente", "confirmado", "en_preparacion", "entregado", "cancelado"}:
        flash("Estado no válido.", "error"); return redirect(url_for("detalle_pedido", id=id))

    cursor = mysql.connection.cursor(DictCursor)
    venta_generada_id = None # Para saber si debemos redirigir a la factura

    try:
        cursor.execute("SELECT estado, cliente_id, metodo_pago FROM pedidos WHERE id = %s", (id,))
        pedido = cursor.fetchone()
        
        if not pedido: 
            flash("El pedido no existe.", "error"); return redirect(url_for("pedidos"))
        
        if pedido["estado"] in {"entregado", "cancelado"}: 
            flash("Este pedido ya está cerrado.", "error"); return redirect(url_for("detalle_pedido", id=id))

        # SI PASA A ENTREGADO -> CREAMOS LA VENTA
        if nuevo_estado == "entregado" and pedido["estado"] != "entregado":
            cursor.execute("SELECT producto_id, cantidad, precio_unitario FROM detalle_pedidos WHERE pedido_id = %s", (id,))
            detalles = cursor.fetchall()
            total_venta = sum(d["cantidad"] * d["precio_unitario"] for d in detalles)
            estado_pago = "Pendiente" if pedido["metodo_pago"] == "Pago Semanal" else "Pagado"

            # 1. Insertar en tabla ventas
            cursor.execute("""
                INSERT INTO ventas (cliente_id, usuario_id, pedido_id, total, metodo_pago, estado_pago) 
                VALUES (%s, %s, %s, %s, %s, %s)
            """, (pedido["cliente_id"], session["usuario_id"], id, total_venta, pedido["metodo_pago"], estado_pago))
            venta_generada_id = cursor.lastrowid

            # 2. Mover detalles y descontar stock
            for d in detalles:
                cursor.execute("""
                    INSERT INTO detalle_ventas (venta_id, producto_id, cantidad, precio, subtotal) 
                    VALUES (%s, %s, %s, %s, %s)
                """, (venta_generada_id, d["producto_id"], d["cantidad"], d["precio_unitario"], d["cantidad"] * d["precio_unitario"]))
                
                cursor.execute("UPDATE productos SET stock = stock - %s WHERE id = %s", (d["cantidad"], d["producto_id"]))

        # Actualizamos el estado del pedido
        cursor.execute("UPDATE pedidos SET estado = %s WHERE id = %s", (nuevo_estado, id))
        mysql.connection.commit()
        
        if venta_generada_id:
            flash("¡Pedido entregado! Se ha generado la factura de venta automáticamente.", "success")
            return redirect(url_for("detalle_venta", id=venta_generada_id)) # Redirige a la factura
        elif nuevo_estado == "cancelado":
            try:
                avisados = notificar_pedido_cancelado(cursor, id, session.get("nombre"))
            except Exception as e:
                print(f"[CORREO] Error preparando la notificación: {e}")
                avisados = None
            if avisados:
                flash("Pedido cancelado. Se envió la notificación por correo al empleado y a los administradores.", "success")
            else:
                flash("Pedido cancelado, pero no se pudo enviar el correo. Revisa MAIL_HOST, MAIL_PORT, MAIL_USER y MAIL_PASSWORD en el archivo .env.", "warning")
        else:
            flash("Estado del pedido actualizado.", "success")
            
    except Exception as e:
        mysql.connection.rollback()
        flash(f"Error al actualizar pedido: {e}", "error")
    finally: 
        cursor.close()
        
    return redirect(url_for("detalle_pedido", id=id))

# ============================================================
# VENTAS (FLUJO UNIFICADO CON SALIDAS)
# ============================================================
@app.route("/ventas")
@login_required
def ventas():
    fecha_desde, fecha_hasta = request.args.get("fecha_desde", "").strip(), request.args.get("fecha_hasta", "").strip()
    cursor = mysql.connection.cursor(DictCursor)
    consulta = "SELECT v.id, v.fecha, v.total, c.nombre AS cliente, u.nombre AS usuario, v.pedido_id FROM ventas v LEFT JOIN clientes c ON v.cliente_id = c.id INNER JOIN usuarios u ON v.usuario_id = u.id WHERE 1 = 1"
    params = []
    if fecha_desde: consulta += " AND DATE(v.fecha) >= %s"; params.append(fecha_desde)
    if fecha_hasta: consulta += " AND DATE(v.fecha) <= %s"; params.append(fecha_hasta)
    consulta += " ORDER BY v.id DESC"
    cursor.execute(consulta, params)
    ventas_lista = cursor.fetchall(); cursor.close()
    return render_template("ventas/lista.html", ventas=ventas_lista, fecha_desde=fecha_desde, fecha_hasta=fecha_hasta)

@app.route("/salidas/nueva")
@login_required
def nueva_salida():
    cursor = mysql.connection.cursor(DictCursor)
    cursor.execute("SELECT id, nombre FROM clientes ORDER BY nombre")
    clientes = cursor.fetchall()
    cursor.execute("SELECT id, codigo, nombre, precio, stock FROM productos WHERE stock > 0 AND activo = TRUE ORDER BY nombre")
    productos = cursor.fetchall(); cursor.close()
    return render_template("salidas/formulario.html", clientes=clientes, productos=productos)

@app.route("/salidas/confirmar", methods=["POST"])
@login_required
def confirmar_salida():
    cliente_id, producto_id, cantidad_raw = request.form.get("cliente_id"), request.form.get("producto_id"), request.form.get("cantidad", "1")
    cursor = mysql.connection.cursor(DictCursor)
    cursor.execute("SELECT nombre FROM clientes WHERE id = %s", (cliente_id,)); cliente = cursor.fetchone()
    cursor.execute("SELECT id, nombre, codigo, precio, stock FROM productos WHERE id = %s", (producto_id,)); producto = cursor.fetchone()
    cursor.close()

    if not cliente or not producto: flash("Los datos del cliente o producto no son válidos.", "error"); return redirect(url_for("nueva_salida"))
    try:
        cantidad = int(cantidad_raw)
        if cantidad <= 0: raise ValueError
    except ValueError: flash("Cantidad no válida.", "error"); return redirect(url_for("nueva_salida"))
    if cantidad > producto["stock"]: flash(f"No hay suficiente stock. Solo quedan {producto['stock']} unidades.", "error"); return redirect(url_for("nueva_salida"))

    return render_template("salidas/confirmar.html", cliente=cliente, producto=producto, cantidad=cantidad, total=producto["precio"] * cantidad, cliente_id=cliente_id, producto_id=producto_id)

@app.route("/salidas/guardar", methods=["POST"])
@login_required
def guardar_salida():
    cliente_id, producto_id, cantidad = request.form.get("cliente_id"), request.form.get("producto_id"), int(request.form.get("cantidad", "0"))
    cursor = mysql.connection.cursor(DictCursor)
    try:
        cursor.execute("SELECT stock, precio FROM productos WHERE id = %s", (producto_id,))
        producto = cursor.fetchone()
        if not producto or cantidad > producto["stock"]: flash("Error con el stock del producto.", "error"); return redirect(url_for("nueva_salida"))

        total_venta, usuario_id = producto["precio"] * cantidad, session.get("usuario_id")
        cursor.execute("INSERT INTO ventas (cliente_id, usuario_id, pedido_id, total, metodo_pago, estado_pago) VALUES (%s, %s, NULL, %s, 'Efectivo', 'Pagado')", (cliente_id, usuario_id, total_venta))
        venta_id = cursor.lastrowid
        cursor.execute("INSERT INTO detalle_ventas (venta_id, producto_id, cantidad, precio, subtotal) VALUES (%s, %s, %s, %s, %s)", (venta_id, producto_id, cantidad, producto["precio"], total_venta))
        cursor.execute("UPDATE productos SET stock = stock - %s WHERE id = %s", (cantidad, producto_id))
        mysql.connection.commit(); flash("Venta registrada correctamente. Stock actualizado.", "success"); return redirect(url_for("detalle_venta", id=venta_id))
    except Exception:
        mysql.connection.rollback(); flash("Ocurrió un error al registrar la venta.", "error"); return redirect(url_for("nueva_salida"))
    finally: cursor.close()

@app.route("/ventas/detalle/<int:id>")
@login_required
def detalle_venta(id):
    cursor = mysql.connection.cursor(DictCursor)
    cursor.execute("SELECT v.id, v.fecha, v.total, v.pedido_id, c.nombre AS cliente, c.telefono, c.correo, c.direccion, u.nombre AS usuario FROM ventas v LEFT JOIN clientes c ON v.cliente_id = c.id INNER JOIN usuarios u ON v.usuario_id = u.id WHERE v.id = %s", (id,))
    venta = cursor.fetchone()
    if not venta: cursor.close(); flash("La venta no existe.", "error"); return redirect(url_for("ventas"))
    cursor.execute("SELECT dv.id, dv.cantidad, dv.precio, dv.subtotal, p.codigo, p.nombre FROM detalle_ventas dv INNER JOIN productos p ON dv.producto_id = p.id WHERE dv.venta_id = %s ORDER BY dv.id", (id,))
    detalles = cursor.fetchall(); cursor.close()
    return render_template("ventas/detalle.html", venta=venta, detalles=detalles)

# ============================================================
# FACTURA Y REPORTES
# ============================================================
@app.route("/ventas/factura/<int:id>")
@login_required
def factura_pdf(id):
    from io import BytesIO
    from reportlab.lib.pagesizes import letter
    from reportlab.lib import colors
    from reportlab.platypus import SimpleDocTemplate, Paragraph, Spacer, Table, TableStyle
    from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
    from reportlab.lib.enums import TA_CENTER

    cursor = mysql.connection.cursor(DictCursor)
    cursor.execute("SELECT v.id, v.fecha, v.total, c.nombre AS cliente, c.telefono, c.correo, c.direccion, u.nombre AS usuario FROM ventas v LEFT JOIN clientes c ON v.cliente_id = c.id INNER JOIN usuarios u ON v.usuario_id = u.id WHERE v.id = %s", (id,))
    venta = cursor.fetchone()
    if not venta: cursor.close(); flash("La venta no existe.", "error"); return redirect(url_for("ventas"))
    cursor.execute("SELECT p.codigo, p.nombre, dv.cantidad, dv.precio, dv.subtotal FROM detalle_ventas dv INNER JOIN productos p ON dv.producto_id = p.id WHERE dv.venta_id = %s ORDER BY dv.id", (id,))
    detalles = cursor.fetchall(); cursor.close()

    buffer = BytesIO()
    documento = SimpleDocTemplate(buffer, pagesize=letter, rightMargin=40, leftMargin=40, topMargin=40, bottomMargin=40)
    estilos = getSampleStyleSheet()
    titulo = ParagraphStyle("TituloFactura", parent=estilos["Title"], alignment=TA_CENTER, fontSize=20, spaceAfter=10)

    elementos = [
        Paragraph("MONTESSORI", titulo),
        Paragraph("<b>FACTURA DE VENTA</b>", estilos["Heading2"]),
        Spacer(1, 10),
        Paragraph(f"<b>Factura N.º:</b> {venta['id']}", estilos["Normal"]),
        Paragraph(f"<b>Fecha:</b> {venta['fecha'].strftime('%d/%m/%Y %H:%M')}", estilos["Normal"]),
        Paragraph(f"<b>Responsable:</b> {venta['usuario']}", estilos["Normal"]),
        Spacer(1, 15),
        Paragraph("<b>DATOS DEL CLIENTE</b>", estilos["Heading3"]),
        Paragraph(f"<b>Nombre:</b> {venta['cliente'] or 'Venta mostrador'}", estilos["Normal"]),
        Paragraph(f"<b>Teléfono:</b> {venta['telefono'] or 'No registrado'}", estilos["Normal"]),
        Paragraph(f"<b>Correo:</b> {venta['correo'] or 'No registrado'}", estilos["Normal"]),
        Paragraph(f"<b>Dirección:</b> {venta['direccion'] or 'No registrada'}", estilos["Normal"]),
        Spacer(1, 20)
    ]

    datos = [["Código", "Producto", "Cantidad", "Precio", "Subtotal"]]
    for d in detalles: datos.append([d["codigo"], d["nombre"], str(d["cantidad"]), f"${d['precio']:,.0f}", f"${d['subtotal']:,.0f}"])
    datos.append(["", "", "", "TOTAL", f"${venta['total']:,.0f}"])

    tabla = Table(datos, colWidths=[65, 180, 55, 80, 90])
    tabla.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, 0), colors.lightgrey), ("TEXTCOLOR", (0, 0), (-1, 0), colors.black),
        ("FONTNAME", (0, 0), (-1, 0), "Helvetica-Bold"), ("GRID", (0, 0), (-1, -1), 0.5, colors.grey),
        ("ALIGN", (2, 1), (-1, -1), "RIGHT"), ("FONTNAME", (3, -1), (-1, -1), "Helvetica-Bold"),
        ("FONTSIZE", (0, 0), (-1, -1), 9), ("BOTTOMPADDING", (0, 0), (-1, 0), 8), ("TOPPADDING", (0, 0), (-1, 0), 8),
    ]))
    elementos.extend([tabla, Spacer(1, 25), Paragraph("Gracias por su compra.", estilos["Normal"]), Paragraph("Montessori - Sistema de gestión de muebles", estilos["Normal"])])
    documento.build(elementos)
    buffer.seek(0)
    return send_file(buffer, as_attachment=True, download_name=f"factura_{id}.pdf", mimetype="application/pdf")

@app.route("/reportes")
@admin_required
def reportes():
    cursor = mysql.connection.cursor(DictCursor)
    cursor.execute("SELECT COUNT(*) AS cantidad, COALESCE(SUM(total), 0) AS total FROM ventas WHERE DATE(fecha) = CURDATE()"); ventas_hoy = cursor.fetchone()
    cursor.execute("SELECT COUNT(*) AS cantidad, COALESCE(SUM(total), 0) AS total FROM ventas WHERE YEAR(fecha) = YEAR(CURDATE()) AND MONTH(fecha) = MONTH(CURDATE())"); ventas_mes = cursor.fetchone()
    cursor.execute("SELECT p.nombre, SUM(dv.cantidad) AS cantidad_vendida FROM detalle_ventas dv INNER JOIN productos p ON dv.producto_id = p.id GROUP BY p.id, p.nombre ORDER BY cantidad_vendida DESC LIMIT 1"); producto_mas_vendido = cursor.fetchone()
    cursor.execute("SELECT id, codigo, nombre, stock, stock_minimo FROM productos WHERE activo = TRUE AND stock <= stock_minimo ORDER BY stock ASC, nombre ASC"); productos_stock_bajo = cursor.fetchall()
    cursor.execute("SELECT COUNT(*) AS cantidad FROM pedidos WHERE estado IN ('pendiente', 'confirmado', 'en_preparacion')"); pedidos_pendientes = cursor.fetchone()
    cursor.execute("SELECT v.id, v.fecha, v.total, c.nombre AS cliente FROM ventas v LEFT JOIN clientes c ON v.cliente_id = c.id ORDER BY v.id DESC LIMIT 10"); ultimas_ventas = cursor.fetchall()
    cursor.close()
    return render_template("reportes.html", ventas_hoy=ventas_hoy, ventas_mes=ventas_mes, producto_mas_vendido=producto_mas_vendido, productos_stock_bajo=productos_stock_bajo, pedidos_pendientes=pedidos_pendientes, ultimas_ventas=ultimas_ventas)

@app.route("/exportar/excel/productos")
@admin_required
def exportar_excel_productos():
    import openpyxl
    from io import BytesIO
    cursor = mysql.connection.cursor(DictCursor)
    cursor.execute("SELECT p.codigo, p.nombre, c.nombre AS categoria, pr.empresa AS proveedor, p.precio, p.stock, p.stock_minimo FROM productos p INNER JOIN categorias c ON p.categoria_id = c.id LEFT JOIN proveedores pr ON p.proveedor_id = pr.id WHERE p.activo = TRUE ORDER BY p.nombre")
    productos = cursor.fetchall(); cursor.close()
    libro = openpyxl.Workbook(); hoja = libro.active; hoja.title = "Inventario"
    hoja.append(["Código", "Producto", "Categoría", "Proveedor", "Precio", "Stock", "Stock mínimo"])
    for p in productos: hoja.append([p["codigo"], p["nombre"], p["categoria"], p["proveedor"] or "Sin proveedor", p["precio"], p["stock"], p["stock_minimo"]])
    stream = BytesIO(); libro.save(stream); stream.seek(0)
    return send_file(stream, as_attachment=True, download_name=f"Inventario_Montessori_{datetime.now().strftime('%Y%m%d')}.xlsx", mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")

@app.route("/exportar/pdf_ventas")
@admin_required
def exportar_pdf_ventas():
    from io import BytesIO
    from reportlab.lib.pagesizes import letter
    from reportlab.pdfgen import canvas
    cursor = mysql.connection.cursor(DictCursor)
    cursor.execute("SELECT v.id, c.nombre AS cliente, v.total, v.fecha FROM ventas v LEFT JOIN clientes c ON v.cliente_id = c.id ORDER BY v.id DESC")
    ventas_lista = cursor.fetchall(); cursor.close()
    buffer = BytesIO(); pdf = canvas.Canvas(buffer, pagesize=letter)
    pdf.setTitle("Reporte de Ventas - Montessori")
    pdf.setFont("Helvetica-Bold", 16); pdf.drawString(50, 750, "Montessori - Reporte de Ventas")
    pdf.setFont("Helvetica", 10); pdf.drawString(50, 733, "Fecha de emisión: " + datetime.now().strftime("%d/%m/%Y %H:%M"))
    y = 700; pdf.setFont("Helvetica-Bold", 10)
    pdf.drawString(50, y, "ID"); pdf.drawString(95, y, "Cliente"); pdf.drawString(335, y, "Total"); pdf.drawString(430, y, "Fecha")
    y -= 20; pdf.setFont("Helvetica", 9)
    for v in ventas_lista:
        if y < 50: pdf.showPage(); y = 750
        pdf.drawString(50, y, str(v["id"])); pdf.drawString(95, y, str(v["cliente"] or "Venta mostrador")[:35])
        pdf.drawString(335, y, f"${v['total']:,.0f}"); pdf.drawString(430, y, str(v["fecha"])[:19]); y -= 18
    pdf.save(); buffer.seek(0)
    return send_file(buffer, as_attachment=True, download_name=f"Reporte_Ventas_{datetime.now().strftime('%Y%m%d')}.pdf", mimetype="application/pdf")

# ============================================================
# SPACEVIEW Y UBICACIÓN
# ============================================================
@app.route("/spaceview")
@app.route("/spaceview/<int:id>")
@login_required
def spaceview(id=None):
    if id is None: id = request.args.get("producto", type=int)
    cursor = mysql.connection.cursor(DictCursor)
    cursor.execute("SELECT p.id, p.codigo, p.nombre, p.material, p.color, p.largo, p.ancho, p.alto, p.precio, p.stock, c.nombre AS categoria FROM productos p INNER JOIN categorias c ON p.categoria_id = c.id WHERE p.activo = TRUE ORDER BY p.nombre ASC")
    productos = cursor.fetchall()
    producto_seleccionado = None
    if id:
        cursor.execute("SELECT p.id, p.codigo, p.nombre, p.material, p.color, p.largo, p.ancho, p.alto, p.precio, p.stock, c.nombre AS categoria FROM productos p INNER JOIN categorias c ON p.categoria_id = c.id WHERE p.id = %s AND p.activo = TRUE", (id,))
        producto_seleccionado = cursor.fetchone()
    cursor.close()
    return render_template("spaceview.html", productos=productos, producto_seleccionado=producto_seleccionado)

@app.route("/api/ubicacion")
def api_ubicacion():
    return jsonify({"nombre": os.getenv("STORE_NAME", "Montessori"), "direccion": os.getenv("STORE_ADDRESS", "Tunja, Boyacá, Colombia"), "latitud": float(os.getenv("STORE_LAT", "5.53528")), "longitud": float(os.getenv("STORE_LNG", "-73.36778"))})

@app.route("/ubicacion")
@login_required
def ubicacion(): return render_template("ubicacion.html")

@app.errorhandler(404)
def pagina_no_encontrada(error):
    return "<h1>Página no encontrada</h1><p>La página que buscas no existe.</p><a href='/dashboard'>Volver al inicio</a>", 404

if __name__ == "__main__":
    app.run(debug=True)
