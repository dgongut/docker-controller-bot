"""
Handlers for the inline buttons.

One function per callback, each declaring beside itself what the dispatcher
needs to know: the arguments it carries, whether it repaints its own message,
whether its argument is a hashed project name. Those facts used to sit in four
dictionaries in config.py, which is how a handler could be complete and
correct and still do nothing.

Everything these handlers act on lives in the core, and they say so at every
use rather than in one import block: at 89 names, a block would hide the
coupling instead of showing it.

Importing this module is what registers the callbacks, so the entry point has
to import it before polling starts.
"""

import html

from telebot.types import InlineKeyboardMarkup

import buttons
import core
import host_registry
import store
from callback_registry import callback
from callback_registry import register as register_callback
from config import SUPPORTED_LANGUAGES
from i18n import get_text


#
# One function per callback, each declaring beside itself what the dispatcher
# needs to know: the arguments it carries, whether it repaints its own message,
# whether its argument is a hashed project name. Those facts used to sit in
# four dictionaries in config.py, which is how a handler could be complete and
# correct and still do nothing.

@callback(
	name='run',
	params=('containerId',),
	multi_action=True,
)
def cb_run(ctx):
	result = core.run(ctx.containerId, ctx.containerName)
	if result is not None:
		core.allow_again(ctx.call)
	if ctx.multiAction:
		core.refresh_multi_action_menu(ctx.chatId, ctx.messageId, [ctx.containerName], succeeded=result is None, pressed=ctx.multiAction)

@callback(
	name='stop',
	params=('containerId',),
	multi_action=True,
)
def cb_stop(ctx):
	result = core.stop(ctx.containerId, ctx.containerName)
	if result is not None:
		core.allow_again(ctx.call)
	if ctx.multiAction:
		core.refresh_multi_action_menu(ctx.chatId, ctx.messageId, [ctx.containerName], succeeded=result is None, pressed=ctx.multiAction)

@callback(
	name='restart',
	params=('containerId',),
	multi_action=True,
)
def cb_restart(ctx):
	result = core.restart(ctx.containerId, ctx.containerName)
	if result is not None:
		core.allow_again(ctx.call)
	if ctx.multiAction:
		core.refresh_multi_action_menu(ctx.chatId, ctx.messageId, [ctx.containerName], succeeded=result is None, pressed=ctx.multiAction)

@callback(
	name='logs',
	params=('containerId',),
)
def cb_logs(ctx):
	core.logs(ctx.containerId, ctx.containerName)

@callback(name="logsPause", params=("containerId",), keeps_message=True)
def cb_logsPause(ctx):
	core.log_followers.pause(ctx.containerId, ctx.containerName, ctx.chatId, ctx.messageId)

@callback(name="logsFollow", params=("containerId",), keeps_message=True)
def cb_logsFollow(ctx):
	core.log_followers.follow(ctx.containerId, ctx.containerName, ctx.chatId, ctx.messageId)

@callback(
	name='logfile',
	params=('containerId',),
)
def cb_logfile(ctx):
	core.log_file(ctx.containerId, ctx.containerName)

@callback(
	name='compose',
	params=('containerId',),
)
def cb_compose(ctx):
	core.compose(ctx.containerId, ctx.containerName)

@callback(
	name='info',
	params=('containerId',),
)
def cb_info(ctx):
	"""Picked from the list of containers, or back from its log."""
	core.info(ctx.containerId, ctx.containerName, core.trail_below_info(ctx.chatId, ctx.messageId, ctx.containerId, ctx.containerName))

# They leave their message themselves: a list in several pieces stays.
@callback(name="open", params=("containerId",), keeps_message=True, once=True)
def cb_open(ctx):
	"""A container's /info, from its name in another screen."""
	core.info(ctx.containerId, ctx.containerName, core.leave_for_name(ctx.chatId, ctx.messageId))

# showProjectInfo is what the button of /info sent before, and may still be in a chat.
@callback(name="showProjectInfo", params=("containerName",), keeps_message=True, once=True, project_arg=True)
@callback(name="openProject", params=("containerName",), keeps_message=True, once=True, project_arg=True)
def cb_openProject(ctx):
	"""What is known of a project, from its name in /list or its button in /info."""
	core.send_project_info(ctx.hostId, ctx.containerName, core.leave_for_name(ctx.chatId, ctx.messageId))

@callback(name="hostUpdates", params=("value",), keeps_message=True, once=True)
def cb_hostUpdates(ctx):
	"""The updates waiting on a host, from their number in /list, which stays: they are a list of their own."""
	core.send_host_updates(ctx.value)

@callback(name="pickAgain", params=("action",))
def cb_pickAgain(ctx):
	"""What pickFrom was before it said of which container."""
	if ctx.action in core.PICKER_ACTIONS:
		core.send_picker(ctx.action)
	else:
		core.dead_end(get_text("error_invalid_selection"), back=None)

# Its container goes as a value: gone or not, what it goes back to is the list.
@callback(name="pickFrom", params=("action", "value"))
def cb_pickFrom(ctx):
	"""Back from a container's log, or its files, to the list it was picked from, where it was."""
	if ctx.action in core.PICKER_ACTIONS:
		core.send_picker(ctx.action, host_id=core.ref_host(ctx.value), acted=[ctx.value])
	else:
		core.dead_end(get_text("error_invalid_selection"), back=None)

@callback(name='infoBack')
def cb_infoBack(ctx):
	"""Back from a container's /info, or a project's, to the screen it was opened from."""
	core.go_back(ctx.chatId, ctx.messageId)

@callback(name="act", params=("value", "containerId"), keeps_message=True, once=True)
def cb_act(ctx):
	"""Starts, stops or restarts a container from its /info, or from the notice that it failed."""
	core.act_from_message(ctx.chatId, ctx.messageId, ctx.value, ctx.containerId, ctx.containerName)

@callback(name="infoLogs", params=("containerId",))
def cb_infoLogs(ctx):
	"""The log of a container from its /info, which is where its Back returns."""
	core.logs(ctx.containerId, ctx.containerName, back=f"info|{ctx.containerId}")

@callback(name="noticeLogs", params=("containerId",), keeps_message=True, once=True)
def cb_noticeLogs(ctx):
	"""The log of a container from the notice that it failed, which stays: it says when it did."""
	core.logs(ctx.containerId, ctx.containerName)

@callback(
	name='infoSetUpdates',
	params=('value', 'containerId'),
	keeps_message=True,
	answer_immediately=False,
)
def cb_infoSetUpdates(ctx):
	"""
	Sets what to do with a container's new versions —the next one round, the
	button says which— and repaints its /info buttons showing it.
	"""
	if ctx.value not in core.UPDATE_MODE_CODES:
		core.answer_callback_quietly(ctx.call.id)
		return
	owner, container = core.find_container(ctx.containerId)
	if container is None:
		core.answer_callback_quietly(ctx.call.id)
		return
	refused = core.set_update_mode(owner.host_id, container.name, container.labels,
								   core.container_image(container), core.UPDATE_MODE_CODES[ctx.value])
	core.repaint_info(ctx.call.id, ctx.chatId, ctx.messageId, ctx.containerId, alert=refused, found=(owner, container))

@callback(
	name='autoUpdateOffer',
	params=('containerId',),
	keeps_message=True,
	answer_immediately=False,
)
def cb_autoUpdateOffer(ctx):
	"""
	The button under a single update's result: from now on the container
	updates on its own. The message keeps what it said and adds that, without
	the button; what stops it is the alert, and the button stays.
	"""
	owner, container = core.find_container(ctx.containerId)
	if container is None:
		core.answer_callback_quietly(ctx.call.id, text=get_text("error_invalid_selection"), show_alert=True)
		return
	refused = core.set_update_mode(owner.host_id, container.name, container.labels,
								   core.container_image(container), "auto")
	if refused:
		core.answer_callback_quietly(ctx.call.id, text=refused, show_alert=True)
		return
	core.answer_callback_quietly(ctx.call.id)
	text = f"{buttons.message_html(ctx.call.message)}\n\n{get_text('auto_update_offer_done')}"
	try:
		core.edit_message_text(text, ctx.chatId, ctx.messageId)
	except Exception as e:
		core.debug(f"Could not say {container.name} now updates on its own: {e}")

@callback(
	name='infoSetNotifications',
	params=('value', 'containerId'),
	keeps_message=True,
	answer_immediately=False,
)
def cb_infoSetNotifications(ctx):
	"""Which of a container's events are announced, from its /info, as infoSetUpdates."""
	if ctx.value not in core.NOTIFICATION_LEVEL_CODES:
		core.answer_callback_quietly(ctx.call.id)
		return
	owner, container = core.find_container(ctx.containerId)
	if container is None:
		core.answer_callback_quietly(ctx.call.id)
		return
	refused = core.set_notification_level(owner.host_id, container.name, container.labels,
										  core.NOTIFICATION_LEVEL_CODES[ctx.value])
	core.repaint_info(ctx.call.id, ctx.chatId, ctx.messageId, ctx.containerId, alert=refused, found=(owner, container))

@callback(
	name='confirmUpdate',
	params=('containerId',),
)
def cb_confirmUpdate(ctx):
	core.confirm_update(ctx.containerId, ctx.containerName)

@callback(
	name='checkUpdate',
	params=('containerId',),
)
def cb_checkUpdate(ctx):
	core.manager_for(ctx.containerId).force_check_update(core.ref_id(ctx.containerId))

@callback(
	name='checkUpdateWholeProject',
	params=('containerName',),
	project_arg=True,
)
def cb_checkUpdateWholeProject(ctx):
	"""Every container of a project, answered in one message."""
	core.check_project_updates(ctx.containerName, ctx.hostId)

@callback(
	name='update',
	params=('containerId',),
)
def cb_update(ctx):
	core.update_container(ctx.containerId, ctx.containerName)

@callback(
	name='updateAll',
)
def cb_updateAll(ctx):
	"""
	Updates everything with a pending update, on every reachable host.

	Host by host in sequence, because updating pulls images and doing several
	machines at once would fight over the same network.
	"""
	core.update_containers([tuple(pair) for pair in core.pending_updates()])

@callback(name="checkAll")
def cb_checkAll(ctx):
	core.check_all_updates()

@callback(name="tagsAll", params=("containerId",))
def cb_tagsAll(ctx):
	"""Every tag of an image, and not only the ones like its own."""
	core.change_tag_container(ctx.containerId, ctx.containerName, every=True)

@callback(
	name='confirmDelete',
	params=('containerId',),
)
def cb_confirmDelete(ctx):
	core.confirm_delete(ctx.containerId, ctx.containerName)

@callback(
	name='askCommand',
	params=('containerId',),
)
def cb_askCommand(ctx):
	core.ask_command(ctx.userId, ctx.containerId, ctx.containerName)

@callback(
	name='exec',
	params=('containerId', 'commandId'),
)
def cb_exec(ctx):
	command = core.take_command_cache(ctx.commandId)
	if command is not None:
		core.execute_command(ctx.containerId, ctx.containerName, command)
	else:
		core.error(f"Command cache not found for ID: {ctx.commandId}")
		core.dead_end(get_text("error_invalid_selection"), back=None)

# Once: already back nothing is kept any more, and closing would take away the
# screen just restored.
@callback(name=core.PREVIOUS_SCREEN, keeps_message=True, once=True)
def cb_previousScreen(ctx):
	"""Back from a question to the screen it was asked on, or out when that is no longer known."""
	if not core.render_previous_screen(ctx.chatId, ctx.messageId):
		core.delete_message(ctx.messageId, ctx.chatId)

@callback(
	name='execBack',
	params=('containerId', 'commandId'),
)
def cb_execBack(ctx):
	"""Back from confirming a command to typing it."""
	core.clear_command_cache(ctx.commandId)
	# The list it was picked from went with the first question: asked again.
	core.ask_command(ctx.userId, ctx.containerId, ctx.containerName, back_callback=core.picker_again("Exec", ctx.containerId))

@callback(name='execPicker')
def cb_execPicker(ctx):
	"""What the Back of typing a command sent before, which is now pickFrom."""
	core.send_picker("Exec")

# The Cancel of a question asked before it had a Back and a Close, which may
# still be in a chat.
@callback(
	name='cancelAskCommand',
)
def cb_cancelAskCommand(ctx):
	core.clear_command_request_state(ctx.userId)

@callback(
	name='cancelExec',
	params=('commandId',),
)
def cb_cancelExec(ctx):
	core.clear_command_cache(ctx.commandId)

@callback(
	name='delete',
	params=('containerId',),
)
def cb_delete(ctx):
	label = core.host_label(ctx.hostId)
	x = core.send_message(message=f'{label}{get_text("deleting", ctx.containerName)}')
	result = core.manager_for(ctx.containerId).delete(
		container_id=core.ref_id(ctx.containerId), container_name=ctx.containerName)
	# delete() builds its message from the short id alone; the host is known
	# here, so this is where it gets said.
	core.replace_message(x, f'{label}{result}', failed=result not in (get_text("deleted_container", ctx.containerName), get_text("error_can_not_do_that")))

@callback(
	name='changeTagContainer',
	params=('containerId',),
)
def cb_changeTagContainer(ctx):
	# The dispatcher has already named it, or answered for it.
	core.change_tag_container(ctx.containerId, ctx.containerName)

@callback(
	name='confirmChangeTag',
	params=('containerId', 'tag'),
)
def cb_confirmChangeTag(ctx):
	# The dispatcher has already named it, or answered for it.
	core.confirm_change_tag(ctx.containerId, ctx.containerName, ctx.tag)

@callback(
	name='changeTag',
	params=('containerId', 'tag'),
)
def cb_changeTag(ctx):
	# The dispatcher has already named it, or answered for it.
	core.update_container(ctx.containerId, ctx.containerName, tag=ctx.tag)

@callback(
	name='toggleUpdate',
	params=('containerId',),
	keeps_message=True,
	answer_immediately=False,
	finds_container=False,
)
def cb_toggleUpdate(ctx):
	with core.update_data_lock:
		containers, selected = core.load_update_data(ctx.chatId, ctx.messageId)
		if not containers:
			core.expire_update_list(ctx.call.id, ctx.chatId, ctx.messageId)
			return
		reference = _listed_reference(containers, ctx)
		if reference is None:
			core.expire_update_list(ctx.call.id, ctx.chatId, ctx.messageId)
			return
		if reference in selected:
			selected.remove(reference)
		else:
			selected.add(reference)
		# The page the tapped button is on, which is the one being looked at.
		page = core.page_of(containers, reference)
		# After marking all and unticking some, the rest is still what one tap ticked.
		core.save_update_data(ctx.chatId, ctx.messageId, containers, selected, page, at_once=None if selected else False)

	# Use synchronous edit for immediate feedback
	try:
		core.repaint_update_list(ctx.chatId, ctx.messageId, containers, selected, page)
		# Answer callback without text (no annoying popup)
		core.answer_callback_quietly(ctx.call.id)
	except Exception as e:
		core.error(f"Error updating toggle: {e}")
		core.answer_callback_quietly(ctx.call.id)

def _listed_reference(containers, ctx):
	"""
	The reference the list holds for the pressed button, or None.

	The dispatcher points a button at the live container when the one it was
	made for has been recreated since, which is right for acting on it and
	wrong here: the list still holds the old reference, so the toggle matched
	nothing. Found by name on the same host instead.
	"""
	for cid, cname in containers:
		if cid == ctx.containerId:
			return cid
	for cid, cname in containers:
		if cname == ctx.containerName and core.ref_host(cid) == core.ref_host(ctx.containerId):
			return cid
	return None

@callback(
	name='toggleUpdateAll',
	keeps_message=True,
	answer_immediately=False,
)
def cb_toggleUpdateAll(ctx):
	with core.update_data_lock:
		containers, selected = core.load_update_data(ctx.chatId, ctx.messageId)
		if not containers:
			core.expire_update_list(ctx.call.id, ctx.chatId, ctx.messageId)
			return
		selected.update(cid for cid, _cname in containers)
		page = core.load_update_page(ctx.chatId, ctx.messageId)
		core.save_update_data(ctx.chatId, ctx.messageId, containers, selected, page, at_once=True)

	# Use synchronous edit for immediate feedback
	try:
		core.repaint_update_list(ctx.chatId, ctx.messageId, containers, selected, page)
		# Answer callback without text (no annoying popup)
		core.answer_callback_quietly(ctx.call.id)
	except Exception as e:
		core.error(f"Error updating toggle all: {e}")
		core.answer_callback_quietly(ctx.call.id)

@callback(
	name='pageUpdate',
	params=('value',),
	keeps_message=True,
	answer_immediately=False,
)
def cb_pageUpdate(ctx):
	"""Shows another page of an update list too long for one keyboard."""
	with core.update_data_lock:
		containers, selected = core.load_update_data(ctx.chatId, ctx.messageId)
		if not containers:
			core.expire_update_list(ctx.call.id, ctx.chatId, ctx.messageId)
			return
		page, _pages = core.update_keyboard_page(containers, ctx.value)
		core.save_update_data(ctx.chatId, ctx.messageId, containers, selected, page)

	try:
		core.repaint_update_list(ctx.chatId, ctx.messageId, containers, selected, page)
	except Exception as e:
		core.debug(f"Could not change the update list page: {e}")
	core.answer_callback_quietly(ctx.call.id)

@callback(
	name='confirmUpdateSelected',
	params=('originalMessageId',),
)
def cb_confirmUpdateSelected(ctx):
	"""Asks before updating what was ticked in one tap. What was ticked one by one is updateTicked."""
	core.confirm_update_selected(ctx.chatId, ctx.messageId)

@callback(
	name='updateEverything',
	params=('originalMessageId',),
)
def cb_updateEverything(ctx):
	"""Everything in the list, without marking it first: then as confirmUpdateSelected."""
	with core.update_data_lock:
		containers, selected = core.load_update_data(ctx.chatId, ctx.messageId)
		if not containers:
			core.dead_end(get_text("update_list_expired"), back=None)
			return
		ticked, at_once = set(selected), core.list_ticked_at_once(ctx.chatId, ctx.messageId)
		selected.update(cid for cid, _cname in containers)
		core.save_update_data(ctx.chatId, ctx.messageId, containers, selected,
							core.load_update_page(ctx.chatId, ctx.messageId), at_once=True)
	core.confirm_update_selected(ctx.chatId, ctx.messageId)
	core.note_previous_selection(ctx.chatId, ctx.messageId, ticked, at_once)

# It leaves its message itself: with nothing ticked any more, it is painted again.
@callback(name="updateTicked", params=("value",), keeps_message=True, once=True)
def cb_updateTicked(ctx):
	"""
	Updates what is ticked in a list with no question, each having been chosen
	already. Only the ones its button was for, which `value` stands for: with
	others ticked meanwhile, by another administrator it can be, it is asked.
	"""
	taken = core.take_update_data(ctx.chatId, ctx.messageId, said=ctx.value, at_once=False)
	if taken is None and core.repaint_if_nothing_ticked(ctx.chatId, ctx.messageId):
		return
	core.leave_screen(ctx.chatId, ctx.messageId)
	if taken is None:
		core.confirm_update_selected(ctx.chatId, ctx.messageId)
		return
	# What the list goes back to being if it is too old to be deleted.
	core.keep_pressed_screen(ctx.chatId, ctx.messageId)
	_update_taken(*taken)

@callback(name="updateAsked", params=("originalMessageId", "value"))
def cb_updateAsked(ctx):
	"""The answer to the question of what to update: the ones it named, or it is asked again."""
	taken = core.take_update_data(ctx.chatId, ctx.originalMessageId, said=ctx.value)
	if taken is None:
		core.confirm_update_selected(ctx.chatId, ctx.originalMessageId)
		return
	_update_taken(*taken)

@callback(
	name='updateSelected',
	params=('originalMessageId',),
)
def cb_updateSelected(ctx):
	"""What updateAsked was before it said which ones."""
	# Taken, not read: a second tap on "confirm" finds nothing and runs nothing.
	_update_taken(*core.take_update_data(ctx.chatId, ctx.originalMessageId))

def _update_taken(containers, selected):
	if not containers or not selected:
		core.dead_end(get_text("update_list_expired"), back=None)
		return
	# Everything ticked ends up in the summary. What was not found or had
	# nothing left to update used to be dropped before the batch, with at most
	# a loose "does not exist" naming an ID, and the count left it out.
	names = {entry[0]: entry[1] for entry in containers}
	targets, missing = [], []
	for ref in core.selected_in_order(containers, selected):
		# Each selection carries its own host: an /updateall list can span
		# machines, so they cannot all be looked up on the local one.
		host_id, name = core.ref_host(ref), names[ref]
		_owner, container = core.find_live_container(ref, name)
		if container is None:
			core.debug(f"Container {ref} ({name}) not found")
			missing.append((host_id, name))
		else:
			targets.append((core.container_ref(host_id, container), container.name))
	# Which of them have nothing left to update is told there, by their image.
	# Not here by what the checks last noted: with those turned off, it said
	# that everything just listed was already up to date.
	core.update_containers(targets, missing=missing)

@callback(
	name='restartWholeProject',
	params=('containerName',),
	project_arg=True,
	multi_action=True,
)
def cb_restartWholeProject(ctx):
	worked = core.restart_compose_project(ctx.containerName, ctx.hostId)
	if ctx.multiAction:
		core.refresh_multi_action_menu(ctx.chatId, ctx.messageId, worked, pressed=ctx.multiAction, project=ctx.containerName)

@callback(
	name='runWholeProject',
	params=('containerName',),
	project_arg=True,
	multi_action=True,
)
def cb_runWholeProject(ctx):
	worked = core.run_compose_project(ctx.containerName, ctx.hostId)
	if ctx.multiAction:
		core.refresh_multi_action_menu(ctx.chatId, ctx.messageId, worked, pressed=ctx.multiAction, project=ctx.containerName)

@callback(
	name='stopWholeProject',
	params=('containerName',),
	project_arg=True,
	multi_action=True,
)
def cb_stopWholeProject(ctx):
	worked = core.stop_compose_project(ctx.containerName, ctx.hostId)
	if ctx.multiAction:
		core.refresh_multi_action_menu(ctx.chatId, ctx.messageId, worked, pressed=ctx.multiAction, project=ctx.containerName)

@callback(
	name='confirmDeleteWholeProject',
	params=('containerName',),
	keeps_message=True,
	project_arg=True,
)
def cb_confirmDeleteWholeProject(ctx):
	project_name = ctx.containerName
	project_info = core.project_on(ctx.hostId, project_name)

	if not project_info:
		core.dead_end(f'{core.host_label(ctx.hostId)}{get_text("error_project_not_found", html.escape(str(project_name)))}')
		return

	# What will actually go: the bot is left out of a whole-project delete.
	going = core.without_the_bot(ctx.hostId, project_info.containers)[0]
	container_count = len(going)
	settings_note = (get_text("confirm_delete_settings")
					 if any(store.has_container_settings(ctx.hostId, c.name) for c in going) else "")
	project_hash = core.register_project_hash(project_name, ctx.hostId)
	# On the list it was pressed on, which is where its Back returns.
	core.leave_screen(ctx.chatId, ctx.messageId)
	core.send_message(
		message=f'{core.host_label(ctx.hostId)}'
				f'{get_text("confirm_delete_project", html.escape(str(project_name)), container_count)}{settings_note}',
		reply_markup=core.create_confirm_keyboard(f"deleteWholeProject|{project_hash}", "button_confirm_delete", style=buttons.RED))

@callback(
	name='deleteWholeProject',
	params=('containerName',),
	project_arg=True,
)
def cb_deleteWholeProject(ctx):
	project_name = ctx.containerName
	core.delete_compose_project(project_name, ctx.hostId)

@callback(name="portsHost", params=("value",))
def cb_portsHost(ctx):
	"""Shows one host's ports from the /ports host list."""
	core.show_container_ports(ctx.value)


@callback(name="portsHosts")
def cb_portsHosts(ctx):
	"""Back from one host's ports to the choice of host."""
	core.send_ports_menu()


@callback(name="pruneHosts", keeps_message=True)
def cb_pruneHosts(ctx):
	"""Back from one host's object types to the choice of host."""
	core.render_prune_hosts(ctx.chatId, ctx.messageId)


@callback(name="pruneHost", params=("value",), keeps_message=True)
def cb_pruneHost(ctx):
	"""Steps into one host from the /prune host list."""
	core.render_prune_types(ctx.chatId, ctx.messageId, ctx.value)


@callback(
	name='prune',
	params=('action', 'value'),
)
def cb_prune(ctx):
	"""
	Confirms and runs a prune on one host.

	`action` is confirmPrune<Kind> or prune<Kind>, `value` is the host. Driving
	the object types off one table rather than four near-identical
	branches, which is what this was.
	"""
	host_id = ctx.value or core.host_registry.local_host_id()
	labels = dict(core.PRUNE_TYPES)

	if ctx.action.startswith("confirmPrune"):
		kind = ctx.action[len("confirmPrune"):]
		if kind not in labels:
			core.warning(f"Unknown prune type: {ctx.action}")
			return
		core.confirm_prune(kind, host_id)
		return

	if not ctx.action.startswith("prune"):
		core.warning(f"Unknown prune action: {ctx.action}")
		return

	kind = ctx.action[len("prune"):]
	if kind not in labels:
		core.warning(f"Unknown prune type: {ctx.action}")
		return

	try:
		owner = core.manager(host_id)
	except core.host_registry.HostUnavailable as e:
		core.host_is_silent(host_id, e.reason)
		return

	# A prune can take minutes: said on the confirmation itself, which without
	# this went on asking until Docker answered.
	working = core.send_message(message=f'{core.host_label(host_id)}'
								f'{get_text("prune_working", get_text(labels[kind]))}')
	result, data, _ = getattr(owner, f"prune_{kind.lower()}")()
	markup = core.create_simple_keyboard("button_close")
	if not data:
		# It failed, or there was nothing to remove: the message says which,
		# and there is nothing to attach.
		core.replace_message(working, result, reply_markup=markup, failed=data is None)
		return
	fichero_temporal = core.get_temporal_file(data, get_text(labels[kind]))
	core.send_document(document=fichero_temporal, reply_markup=markup, caption=result, over=working)


@callback(
	name='generatePort',
	params=("value",),
)
def cb_generatePort(ctx):
	# Generate a random available port
	port = core.get_random_available_port(ctx.value)

	# Build the message with the generated port
	if port:
		result_message = get_text("ports_generated_port", port)
	else:
		result_message = get_text("ports_no_available_port")

	# To copy it, which is what one is asked for.
	answers = [button for button in (buttons.copy_button(get_text("button_copy"), port),) if button]
	core.dead_end(result_message, back=f"portsHost|{ctx.value or core.host_registry.local_host_id()}", answers=answers)

@callback(
	name='checkPort',
	params=("value",),
)
def cb_checkPort(ctx):
	# Ask user for port to check
	core.ask_port_to_check(ctx.userId, ctx.value)

@callback(
	name='cancelCheckPort',
)
def cb_cancelCheckPort(ctx):
	# Cancel port check request
	core.clear_port_check_request_state(ctx.userId)

@callback(
	name='settings',
	keeps_message=True,
)
def cb_settings(ctx):
	core.render_settings(ctx.chatId, ctx.messageId)

@callback(
	name='settingsToggle',
	params=('field',),
	keeps_message=True,
	once=True,
)
def cb_settingsToggle(ctx):
	if ctx.field in core.SETTINGS_TOGGLES:
		store.toggle(f"bot.{ctx.field}")
		if ctx.field == "telemetry" and not store.get("bot.telemetry"):
			core.telemetry_client.forget()
		core.render_settings(ctx.chatId, ctx.messageId, core.SETTINGS_TOGGLE_SCREEN.get(ctx.field, "main"))
	else:
		core.warning(f"Ignored toggle of unknown setting: {ctx.field}")

@callback(
	name='settingsUpdates',
	keeps_message=True,
)
def cb_settingsUpdates(ctx):
	# Back here from a per-container list, which is not shown any more: a tap
	# still on its way only says so, instead of landing on what this shows.
	with core.container_list_lock:
		core.clear_container_list(ctx.chatId, ctx.messageId)
	core.render_settings(ctx.chatId, ctx.messageId, "updates")

@callback(
	name='settingsContainers',
	keeps_message=True,
)
def cb_settingsContainers(ctx):
	"""What the update check does with each container: the hosts, or the only list."""
	# Back here from a list, which is not shown any more.
	with core.container_list_lock:
		core.clear_container_list(ctx.chatId, ctx.messageId)
	core.show_settings_containers(ctx.chatId, ctx.messageId)

@callback(
	name='settingsNotifications',
	keeps_message=True,
)
def cb_settingsNotifications(ctx):
	"""Which events each container announces: the hosts, or the only list."""
	with core.container_list_lock:
		core.clear_container_list(ctx.chatId, ctx.messageId)
	core.show_settings_containers(ctx.chatId, ctx.messageId, kind="notifications")

@callback(
	name='ctrHost',
	params=('field', 'value'),
	keeps_message=True,
)
def cb_ctrHost(ctx):
	"""One host's containers in a per-container list, of the kind the button says."""
	kind = ctx.field if ctx.field in core.CONTAINER_LIST_KINDS else "updates"
	# Paused since the picker was drawn: it is not asked anything, as the
	# pause promises, and the picker names it with what it keeps instead.
	if host_registry.host(ctx.value) is None or host_registry.is_paused(ctx.value):
		core.show_settings_containers(ctx.chatId, ctx.messageId, kind=kind)
		return
	core.show_settings_containers_list(ctx.chatId, ctx.messageId, ctx.value, kind=kind)

@callback(
	name='ctrToggle',
	params=('field', 'containerIdx', 'value'),
	keeps_message=True,
	answer_immediately=False,
)
def cb_ctrToggle(ctx):
	"""Moves a container of the list on to the value its button says."""
	data = core.load_container_list(ctx.chatId, ctx.messageId, ctx.field)
	try:
		index = int(ctx.containerIdx)
	except (TypeError, ValueError):
		index = -1
	codes = core.container_list_codes(data)
	if data is None or not 0 <= index < len(data["items"]) or ctx.value not in codes:
		core.expire_container_list(ctx.call.id)
		return
	refused = core.toggle_in_container_list(data, index, codes[ctx.value])
	# The tap asked the daemon, which takes a moment. Back, another page or
	# another host may have been pressed meanwhile: the list as it is now is
	# what gets the refreshed item and the repaint, or nothing does.
	with core.container_list_lock:
		current = core.load_container_list(ctx.chatId, ctx.messageId, ctx.field)
		if (current is None or index >= len(current["items"])
				or current["items"][index][0] != data["items"][index][0]):
			core.expire_container_list(ctx.call.id)
			return
		current["items"][index] = data["items"][index]
		core.save_container_list(ctx.chatId, ctx.messageId, current)
	_text, markup = core.build_settings_containers_list(current)
	core.repaint_markup(ctx.call.id, ctx.chatId, ctx.messageId, markup, alert=refused)

@callback(
	name='ctrPage',
	params=('field', 'value'),
	keeps_message=True,
	answer_immediately=False,
)
def cb_ctrPage(ctx):
	"""Another page of a per-container list too long for one keyboard."""
	with core.container_list_lock:
		data = core.load_container_list(ctx.chatId, ctx.messageId, ctx.field)
		if data is None:
			core.expire_container_list(ctx.call.id)
			return
		data["page"], _pages = core.update_keyboard_page(data["items"], ctx.value)
		core.save_container_list(ctx.chatId, ctx.messageId, data)
	_text, markup = core.build_settings_containers_list(data)
	core.repaint_markup(ctx.call.id, ctx.chatId, ctx.messageId, markup)

@callback(
	name='settingsLanguage',
	keeps_message=True,
)
def cb_settingsLanguage(ctx):
	core.show_settings_language(ctx.chatId, ctx.messageId)

@callback(
	name='settingsSetLanguage',
	params=('value',),
	keeps_message=True,
)
def cb_settingsSetLanguage(ctx):
	if ctx.value in SUPPORTED_LANGUAGES:
		store.set("bot.language", ctx.value)
		# Telegram holds the command menu on its side, already
		# translated, so it has to be published again or it would stay
		# in the previous language.
		core.register_bot_commands()
		core.render_settings(ctx.chatId, ctx.messageId)
	else:
		core.warning(f"Ignored unsupported language: {ctx.value}")

@callback(
	name='settingsTelemetry',
	keeps_message=True,
)
def cb_settingsTelemetry(ctx):
	core.render_settings(ctx.chatId, ctx.messageId, "telemetry")

@callback(
	name='telemetryShow',
	keeps_message=True,
)
def cb_telemetryShow(ctx):
	text, markup = core.build_telemetry_preview()
	core.edit_message_text(text, ctx.chatId, ctx.messageId, reply_markup=markup)

@callback(
	name='telemetryAccept',
	keeps_message=True,
)
def cb_telemetryAccept(ctx):
	# The notice is gone, but 5.0.0_RC5 sent it with these two buttons, and a
	# press on an already sent one must not end in an error.
	core.edit_message_reply_markup(ctx.chatId, ctx.messageId, InlineKeyboardMarkup())

@callback(
	name='telemetryDisable',
	keeps_message=True,
)
def cb_telemetryDisable(ctx):
	core.disable_telemetry()
	core.edit_message_reply_markup(ctx.chatId, ctx.messageId, InlineKeyboardMarkup())
	core.send_message(message=get_text("telemetry_disabled"))

@callback(
	name='settingsColumns',
	keeps_message=True,
)
def cb_settingsColumns(ctx):
	core.show_settings_columns(ctx.chatId, ctx.messageId)

@callback(
	name='settingsSetColumns',
	params=('value',),
	keeps_message=True,
)
def cb_settingsSetColumns(ctx):
	try:
		store.set("bot.button_columns", max(1, min(int(ctx.value), 8)))
	except (TypeError, ValueError):
		core.warning(f"Ignored invalid button column count: {ctx.value}")
	core.render_settings(ctx.chatId, ctx.messageId)

# When to check had three screens of its own, whose buttons may still be in a chat.
@callback(name="settingsUpdateWhen", keeps_message=True)
@callback(name="settingsUpdateIntervalPick", keeps_message=True)
def cb_settingsUpdateWhen(ctx):
	core.render_settings(ctx.chatId, ctx.messageId, "updates")

@callback(name="settingsUpdateTimePick", keeps_message=True)
def cb_settingsUpdateTimePick(ctx):
	core.render_settings(ctx.chatId, ctx.messageId, "updates:times")

@callback(
	name='settingsUpdateEvery',
	keeps_message=True,
)
def cb_settingsUpdateEvery(ctx):
	core.choose_update_interval(ctx.chatId, ctx.messageId)

@callback(
	name='settingsUpdateIntervalSet',
	params=('value',),
	keeps_message=True,
)
def cb_settingsUpdateIntervalSet(ctx):
	core.set_update_interval(ctx.chatId, ctx.messageId, ctx.value)

@callback(
	name='settingsAskInterval',
)
def cb_settingsAskInterval(ctx):
	core.ask_text_input(ctx.userId, "check_update_every_hours", "settings_ask_interval", back_to="updates:interval")

@callback(
	name='settingsUpdateAtTimes',
	keeps_message=True,
)
def cb_settingsUpdateAtTimes(ctx):
	core.choose_update_times(ctx.chatId, ctx.messageId)

@callback(
	name='settingsUpdateTimeToggle',
	params=('value',),
	keeps_message=True,
	once=True,
	answer_immediately=False,
)
def cb_settingsUpdateTimeToggle(ctx):
	core.toggle_update_hour(ctx.call.id, ctx.chatId, ctx.messageId, ctx.value)

@callback(
	name='settingsUpdateTimeType',
)
def cb_settingsUpdateTimeType(ctx):
	core.ask_update_time(ctx.userId)

@callback(
	name='settingsUpdateTimeRemove',
	params=('value',),
	keeps_message=True,
)
def cb_settingsUpdateTimeRemove(ctx):
	core.remove_update_time(ctx.chatId, ctx.messageId, ctx.value)

@callback(
	name='settingsAskChannel',
)
def cb_settingsAskChannel(ctx):
	core.ask_text_input(ctx.userId, "notification_channel", "settings_ask_channel", back_to="main")

@callback(
	name='settingsClearChannel',
	keeps_message=True,
)
def cb_settingsClearChannel(ctx):
	store.set("bot.notification_channel", "")
	core.render_settings(ctx.chatId, ctx.messageId)
	core.send_message(message=get_text("settings_channel_cleared"))

@callback(
	name='cancelTextInput',
)
def cb_cancelTextInput(ctx):
	# The question of this message, whoever it was asked: another one asked
	# since goes on waiting for its answer.
	pending = core.drop_typed_questions(ctx.userId, ctx.messageId, ctx.chatId) or {}
	core.hand_over_start_menu(ctx.chatId, pending.get("origin"))
	core.send_settings_menu(screen=pending.get("asked_from") or pending.get("back_to") or "main")

@callback(
	name='startMenu',
	keeps_message=True,
)
def cb_startMenu(ctx):
	core.render_start_menu(ctx.chatId, ctx.messageId)

@callback(
	name='startCategory',
	params=('value',),
	keeps_message=True,
)
def cb_startCategory(ctx):
	"""Back from a command to the menu, with the category it is in unfolded."""
	core.render_start_menu(ctx.chatId, ctx.messageId, ctx.value)

@callback(
	name='startCommand',
	params=('value',),
	keeps_message=True,
)
def cb_startCommand(ctx):
	ctx.action = core.COMMAND_ACTIONS.get(f"/{ctx.value}")
	if ctx.action is None:
		core.warning(f"Unknown start menu command: {ctx.value}")
		return
	# The same command as typing it, so it counts as the same thing.
	core.count_usage(f"cmd_{ctx.value}")
	# Whatever menu the command opens is painted on this message, with the way
	# back to the screen its button was on. A command that only says something
	# —a version, nothing to start— says it below, and the menu stays.
	# Nothing of a command opened on this message before is left under the next.
	core.leave_command_menu(ctx.chatId, ctx.messageId)
	core.hand_over_start_menu(ctx.chatId, core.start_origin_for(ctx.value), ctx.messageId)
	try:
		ctx.action(user_id=ctx.userId, chat_id=ctx.chatId)
	finally:
		core.withdraw_start_menu()

# Project navigation is one shape repeated per action: a button that steps into
# a Compose project, and one that comes back out. Written by hand that was 22
# callbacks with two distinct bodies between them, each needing entries in
# several registries, so adding an action meant ten edits across two files.
PROJECT_NAVIGATION_ACTIONS = (
	"Run", "Stop", "Restart", "Delete", "Exec",
	"Logs", "Logfile", "Info", "Compose", "CheckUpdate", "ChangeTag",
)

# The actions whose menus stay open for multi-selection, and so have to keep
# the session pointed at the right level.
PROJECT_MULTI_SELECTION_ACTIONS = frozenset({"Run", "Stop", "Restart"})


def register_project_navigation(action):
	"""Registers the enter/back pair of callbacks for one action."""
	multi = action in PROJECT_MULTI_SELECTION_ACTIONS

	def enter(ctx):
		if multi:
			core.enter_project_multi_aware(action, ctx.containerName, ctx.chatId, ctx.messageId, ctx.hostId)
		else:
			core.handle_enter_project_level2(action, ctx.containerName, ctx.chatId, ctx.messageId,
											host_id=ctx.hostId)

	def back(ctx):
		# The button carries no reference, so the dispatcher can only guess the
		# local host; the message itself remembers which one it was showing.
		host_id = core.message_host(ctx.chatId, ctx.messageId) or ctx.hostId
		if multi:
			core.back_to_level1_multi_aware(action, ctx.chatId, ctx.messageId, host_id)
			return
		core.render_level1(action, ctx.chatId, ctx.messageId, host_id)

	enter.__name__ = f"cb_enter{action}Project"
	back.__name__ = f"cb_backTo{action}Level1"

	register_callback(f"enter{action}Project", enter, params=("containerName",),
					keeps_message=True, project_arg=True)
	register_callback(f"backTo{action}Level1", back, keeps_message=True)


for _action in PROJECT_NAVIGATION_ACTIONS:
	register_project_navigation(_action)


@callback(name="pickHosts", params=("action",), keeps_message=True)
def cb_pickHosts(ctx):
	"""Back from one host's list to the choice of host."""
	core.render_host_picker(ctx.chatId, ctx.messageId, ctx.action)

@callback(name="pickHost", params=("action", "value"), keeps_message=True)
def cb_pickHost(ctx):
	"""Steps into one host from a picker that offered several."""
	core.render_picker_for_host(ctx.chatId, ctx.messageId, ctx.action, ctx.value)


@callback(name="pickPage", params=("action", "field", "value"), keeps_message=True)
def cb_pickPage(ctx):
	"""Shows another page of a container picker too long for one keyboard."""
	try:
		page = int(ctx.value)
	except (TypeError, ValueError):
		page = 0
	core.write_cache_item(core.picker_page_key(ctx.chatId, ctx.messageId), page)
	# `field` is the host the list is about.
	core.back_to_level1_multi_aware(ctx.action, ctx.chatId, ctx.messageId, ctx.field)


# --- HOSTS ---------------------------------------------------------------

@callback(name="settingsHosts", keeps_message=True)
def cb_settingsHosts(ctx):
	core.render_settings(ctx.chatId, ctx.messageId, "hosts")


@callback(name="settingsHost", params=("value",), keeps_message=True)
def cb_settingsHost(ctx):
	"""
	One host's screen. Doubles as the "test again" button: rebuilding the
	screen re-runs the check, so there is nothing extra to wire up.
	"""
	built = core.build_settings_host(ctx.value)
	if not built:
		core.render_settings(ctx.chatId, ctx.messageId, "hosts")
		return
	text, markup = built
	core.edit_message_text(text, ctx.chatId, ctx.messageId, reply_markup=markup)


@callback(name="settingsHostAdd", keeps_message=False)
def cb_settingsHostAdd(ctx):
	core.ask_text_input(ctx.userId, "host_add", "settings_host_ask", back_to="hosts")


@callback(name="settingsHostUrl", params=("value",), keeps_message=False)
def cb_settingsHostUrl(ctx):
	core.ask_host_url(ctx.userId, ctx.value)


@callback(name="settingsHostUrlConfirm", params=("value",), keeps_message=True, answer_immediately=False)
def cb_settingsHostUrlConfirm(ctx):
	core.confirm_host_url(ctx.call.id, ctx.userId, ctx.chatId, ctx.messageId, ctx.value)


@callback(name="settingsHostUrlCancel", params=("value",), keeps_message=True, answer_immediately=False)
def cb_settingsHostUrlCancel(ctx):
	core.cancel_host_url(ctx.call.id, ctx.userId, ctx.chatId, ctx.messageId, ctx.value)


@callback(name="settingsHostRename", params=("value",), keeps_message=False)
def cb_settingsHostRename(ctx):
	core.ask_text_input(ctx.userId, f"host_rename:{ctx.value}", "settings_host_ask_name", back_to="hosts", asked_from=f"host:{ctx.value}",
						prompt_args=(core.host_alias(ctx.value),))


# Once: the screen takes a while when the host does not answer, and a second tap
# meanwhile undid the first.
@callback(name="settingsHostPause", params=("value",), keeps_message=True, once=True)
def cb_settingsHostPause(ctx):
	"""
	Pauses a host, or resumes it. One button: the screen it repaints says which
	of the two it now offers, so there is no state to get out of step.

	No confirmation, unlike removing: pausing loses nothing and the same button
	undoes it.
	"""
	paused = not host_registry.is_paused(ctx.value)
	if host_registry.set_paused(ctx.value, paused):
		if paused:
			# Nothing will ask this host anything until it is resumed, so its
			# connection is closed rather than left open — behind an ssh one
			# there is a process, and a host paused for a week would hold it
			# for a week.
			core.disconnect_host(ctx.value)
		core.send_message(message=get_text(
			"settings_host_paused_done" if paused else "settings_host_resumed_done",
			core.host_alias(ctx.value)))
	built = core.build_settings_host(ctx.value)
	if not built:
		core.render_settings(ctx.chatId, ctx.messageId, "hosts")
		return
	text, markup = built
	core.edit_message_text(text, ctx.chatId, ctx.messageId, reply_markup=markup)


@callback(name="settingsHostRemove", params=("value",), keeps_message=True)
def cb_settingsHostRemove(ctx):
	built = core.build_settings_host_remove(ctx.value)
	if not built:
		core.render_settings(ctx.chatId, ctx.messageId, "hosts")
		return
	text, markup = built
	core.edit_message_text(text, ctx.chatId, ctx.messageId, reply_markup=markup)


@callback(name="settingsHostRemoveConfirm", params=("value",), keeps_message=True)
def cb_settingsHostRemoveConfirm(ctx):
	alias = core.host_alias(ctx.value)
	orphaned = core.schedule_manager.on_host(ctx.value)
	if host_registry.remove_host(ctx.value):
		# The supervisor notices on its next pass and stops that host's event
		# stream; dropping the manager keeps a stale client from being reused
		# if the same id ever comes back. Only this host's: the rest of the
		# fleet has no reason to reconnect because one of them was removed.
		core.forget_manager(ctx.value)
		core.send_message(message=get_text("settings_host_removed", alias))
		# Switched off rather than deleted: moving one to another host and
		# switching it back on is a couple of taps, while a cron and a command
		# typed long ago are gone for good.
		names = []
		for task in orphaned:
			if core.schedule_manager.update(task["id"], enabled=False):
				names.append(task["name"])
		if names:
			listed = core.bullets(f"<b>{html.escape(name)}</b>" for name in names)
			core.send_message(message=get_text("settings_host_schedules_disabled", listed))
	core.render_settings(ctx.chatId, ctx.messageId, "hosts")


# --- EQUIPOS -------------------------------------------------------------

def _paint_machine_screen(ctx, built):
	"""Shows a machine screen, or the list when the machine is gone."""
	if not built:
		core.render_settings(ctx.chatId, ctx.messageId, "machines")
		return
	text, markup = built
	core.edit_message_text(text, ctx.chatId, ctx.messageId, reply_markup=markup)


@callback(name="settingsMachines", keeps_message=True)
def cb_settingsMachines(ctx):
	core.render_settings(ctx.chatId, ctx.messageId, "machines")


@callback(name="settingsMachine", params=("value",), keeps_message=True)
def cb_settingsMachine(ctx):
	"""One machine's screen. Repainting it re-runs the status probe."""
	_paint_machine_screen(ctx, core.build_settings_machine(ctx.value))


@callback(name="settingsMachineAdd", keeps_message=False)
def cb_settingsMachineAdd(ctx):
	core.ask_text_input(ctx.userId, "machine_add", "settings_machine_ask", back_to="machines", asked_from="machines")


@callback(name="settingsMachineRename", params=("value",), keeps_message=False)
def cb_settingsMachineRename(ctx):
	core.ask_machine_rename(ctx.userId, ctx.value)


@callback(name="settingsMachineSsh", params=("value",), keeps_message=False)
def cb_settingsMachineSsh(ctx):
	core.ask_machine_ssh(ctx.userId, ctx.value)


@callback(name="settingsMachineShutdownCommand", params=("value",), keeps_message=False)
def cb_settingsMachineShutdownCommand(ctx):
	core.ask_machine_command(ctx.userId, ctx.value, "shutdown")


@callback(name="settingsMachineRebootCommand", params=("value",), keeps_message=False)
def cb_settingsMachineRebootCommand(ctx):
	core.ask_machine_command(ctx.userId, ctx.value, "reboot")


# Once: sending the packet takes no time, but a second tap on a card that has
# not repainted yet is not asking for anything else.
@callback(name="settingsMachineWake", params=("value",), keeps_message=True, once=True)
def cb_settingsMachineWake(ctx):
	core.wake_machine(ctx.value)
	_paint_machine_screen(ctx, core.build_settings_machine(ctx.value))


@callback(name="settingsMachineShutdown", params=("value",), keeps_message=True)
def cb_settingsMachineShutdown(ctx):
	_paint_machine_screen(ctx, core.build_settings_machine_shutdown(ctx.value))


@callback(name="settingsMachineReboot", params=("value",), keeps_message=True)
def cb_settingsMachineReboot(ctx):
	_paint_machine_screen(ctx, core.build_settings_machine_reboot(ctx.value))


@callback(name="settingsMachineRemove", params=("value",), keeps_message=True)
def cb_settingsMachineRemove(ctx):
	_paint_machine_screen(ctx, core.build_settings_machine_remove(ctx.value))


# Once: a second tap while the ssh command is running would run it twice.
@callback(name="settingsMachineShutdownConfirm", params=("value",), keeps_message=True, once=True)
def cb_settingsMachineShutdownConfirm(ctx):
	core.power_machine(ctx.value, reboot=False)
	_paint_machine_screen(ctx, core.build_settings_machine(ctx.value))


@callback(name="settingsMachineRebootConfirm", params=("value",), keeps_message=True, once=True)
def cb_settingsMachineRebootConfirm(ctx):
	core.power_machine(ctx.value, reboot=True)
	_paint_machine_screen(ctx, core.build_settings_machine(ctx.value))


@callback(name="settingsMachineRemoveConfirm", params=("value",), keeps_message=True)
def cb_settingsMachineRemoveConfirm(ctx):
	entry = core.machines.machine(ctx.value)
	name = html.escape(entry["name"]) if entry else ctx.value
	if core.machines.remove_machine(ctx.value):
		core.send_message(message=get_text("settings_machine_removed", name))
	core.render_settings(ctx.chatId, ctx.messageId, "machines")


@callback(name="muteFor", params=("value",))
def cb_muteFor(ctx):
	if not core.mute_for(ctx.value):
		core.dead_end(get_text("error_invalid_selection"), back=None)


@callback(name="unmute")
def cb_unmute(ctx):
	core.unmute(asked=True)


@callback(name="cerrar")
def cb_cerrar(ctx):
	"""Closes a menu, dropping everything cached against its message."""
	# And a command that was waiting to be confirmed: it may carry a password.
	markup = buttons.message_markup(ctx.call.message)
	rows = getattr(markup, "keyboard", None)
	for button in (button for row in rows for button in row) if isinstance(rows, list) else ():
		if str(button.callback_data).startswith("exec|"):
			core.clear_command_cache(button.callback_data.split("|")[-1])
	core.leave_command_menu(ctx.chatId, ctx.messageId)
