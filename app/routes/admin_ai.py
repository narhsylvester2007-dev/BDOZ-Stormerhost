from flask import Blueprint, render_template, request, redirect, url_for, flash, jsonify
from flask_login import login_required, current_user
from app.models import KnowledgeBase
from app import db
from app.services.knowledge_base import invalidate_cache

admin_ai_bp = Blueprint('admin_ai', __name__)


@admin_ai_bp.route('/admin/ai-knowledge')
@login_required
def admin_knowledge():
    if current_user.role != 'admin':
        return redirect(url_for('dashboard.index'))
    entries = KnowledgeBase.query.order_by(KnowledgeBase.category, KnowledgeBase.title).all()
    categories = ['faq', 'order', 'withdrawal', 'api', 'guide', 'general']
    return render_template('dashboard/admin_ai_knowledge.html', entries=entries, categories=categories)


@admin_ai_bp.route('/admin/ai-knowledge/create', methods=['POST'])
@login_required
def create_knowledge():
    if current_user.role != 'admin':
        return redirect(url_for('dashboard.index'))
    entry = KnowledgeBase(
        category=request.form.get('category', 'general').strip().lower(),
        title=request.form.get('title', '').strip(),
        content=request.form.get('content', '').strip(),
        keywords=request.form.get('keywords', '').strip(),
    )
    if not entry.title or not entry.content:
        flash('Title and content are required.', 'error')
        return redirect(url_for('admin_ai.admin_knowledge'))
    db.session.add(entry)
    db.session.commit()
    invalidate_cache()
    flash('Knowledge base entry created.', 'completed')
    return redirect(url_for('admin_ai.admin_knowledge'))


@admin_ai_bp.route('/admin/ai-knowledge/<int:entry_id>/edit', methods=['POST'])
@login_required
def edit_knowledge(entry_id):
    if current_user.role != 'admin':
        return redirect(url_for('dashboard.index'))
    entry = KnowledgeBase.query.get_or_404(entry_id)
    entry.category = request.form.get('category', entry.category).strip().lower()
    entry.title = request.form.get('title', entry.title).strip()
    entry.content = request.form.get('content', entry.content).strip()
    entry.keywords = request.form.get('keywords', entry.keywords).strip()
    entry.is_active = request.form.get('is_active') == 'on'
    db.session.commit()
    invalidate_cache()
    flash('Knowledge base entry updated.', 'completed')
    return redirect(url_for('admin_ai.admin_knowledge'))


@admin_ai_bp.route('/admin/ai-knowledge/<int:entry_id>/delete', methods=['POST'])
@login_required
def delete_knowledge(entry_id):
    if current_user.role != 'admin':
        return redirect(url_for('dashboard.index'))
    entry = KnowledgeBase.query.get_or_404(entry_id)
    db.session.delete(entry)
    db.session.commit()
    invalidate_cache()
    flash('Knowledge base entry deleted.', 'completed')
    return redirect(url_for('admin_ai.admin_knowledge'))
