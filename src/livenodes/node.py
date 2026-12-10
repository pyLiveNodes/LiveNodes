import sys
import asyncio
from functools import partial
import multiprocessing as mp
import pathlib
import traceback
import logging

from .components.utils.perf import Time_Per_Call, Time_Between_Call
from .components.port import Port

from .components.node_connector import Connectionist
from .components.node_logger import Logger
from .components.node_serializer import Serializer
from .components.bridges import Multiprocessing_Data_Storage

INSTALL_LOC = str(pathlib.Path(__file__).parent.resolve())

class Node(Connectionist, Logger, Serializer):
    # === Information Stuff =================
    # ports_in = [Port('port 1')] this is inherited from the connecitonist and should be defined by every node!
    # ports_out = [Port('port 1')]

    category = "Default"
    description = ""

    example_init = {}

    # === Basic Stuff =================
    def __init__(self,
                 name="Name",
                 should_time=False,
                 compute_on="",
                 **kwargs):

        super().__init__(name=name, **kwargs)

        reserved_sequences = ['->', '[', ']', '.']
        if any(ext in name for ext in reserved_sequences):
            raise ValueError(f'Node name must not contain any of the following: {reserved_sequences}, got: {name}')

        self.should_time = should_time
        self.compute_on = compute_on
        # Fix this on creation such that we can still identify a node if it was pickled into another (spawned) process
        self._id_ = id(self)
        
        self._perf_user_fn = Time_Per_Call()
        self._perf_framework = Time_Between_Call()
        if should_time:
            self._call_user_fn_process = partial(self._perf_framework.call_fn, partial(self._perf_user_fn.call_fn, self._call_user_fn))
        else:
            self._call_user_fn_process = self._call_user_fn
        # _process calls process() directly (same error handling) unless timing or a custom _call_user_fn is used
        self._inline_process = not should_time and type(self)._call_user_fn is Node._call_user_fn

        self.bridge_listeners = []

        self.locked = mp.Event()

        self._ctr = None

        # output port lookups, cached in ready() (see _cache_out_ports)
        self._out_ports = None

        self.ret_accumulated = None
        self._bridges_closed = None

        self.stopped = False
        

    def __repr__(self):
        return str(self)
        # return f"{str(self)} Settings:{json.dumps(self._serialize())}"

    def __hash__(self) -> int:
        return id(self)

    # === Connection Stuff =================
    def add_input(self, emit_node: 'Node', emit_port:Port, recv_port:Port):
        if not isinstance(emit_node, Node):
            raise ValueError("Emitting Node must be of instance Node. Got:",
                             emit_node)

        if not emit_port.can_input_to(recv_port):
            self.info(recv_port.accepts_inputs(emit_port.example_values))
            raise ValueError(f'Port {str(emit_port)} cannot input into {str(recv_port)}')

        return super().add_input(emit_node, emit_port, recv_port)

    # # === Subclass Validation Stuff =================
    def __init_subclass__(self, abstract_class=False):
        """
        Check if a new class instance is valid, ie if channels are correct, info is existing etc
        """
        self.abstract_class = abstract_class
        if not abstract_class:
            ### check if ports where set correctly
            if self.ports_in is None:
                raise Exception('Class is required to define input ports.')
            else:
                for p in self.ports_in:
                    if (not isinstance(p, Port)) or (p.__class__ == Port):
                        raise Exception('Input ports must be subclasses of port. Got: ', p.__class__, p)

            if self.ports_out is None:
                raise Exception('Class is required to define output ports.')
            else:
                for p in self.ports_out:
                    if (not isinstance(p, Port)) or (p.__class__ == Port):
                        raise Exception('Output ports must be subclasses of port. Got: ', p.__class__, p)
        # if len(self.ports_in.example_values) <= 0:
        #     raise Exception('Ports likely still set to default')
        # else:
        #     # check if check_value is implemented -> also a good way to know if Port instead of a subclass is used
        #     for val in self.ports_in.example_values:
        #         self.ports_in.check_value(val)



    def _call_user_fn(self, _fn, _fn_name, *args, **kwargs):
        try:
            return _fn(*args, **kwargs)
        except Exception as e:
            self.error(f'failed to execute {_fn_name}')
            self.error(e)
            self.error(traceback.format_exc())


    # === API for Computers =================

    # no further inputs, outputs or settings changes are allowed and we will resolve connections
    # TODO: actually lock those ressources
    # _main thread
    def lock(self):
        self.info('Locking')
        self.locked.set()

        self.info('Resolving Bridges')
        send_endpoint_pairs = []
        recv_endpoint_pairs = []

        for con in self.input_connections:
            send_endpoint, recv_endpoint = Multiprocessing_Data_Storage.resolve_bridge(con)
            send_endpoint_pairs.append((con, send_endpoint))
            recv_endpoint_pairs.append((con, recv_endpoint))

        self.info('Ready to proceed with run calls')
        # self.error('unique send bridges', np.unique([str(b[1]) for b in send_endpoint_pairs], return_counts=True))
        # self.error('unique recv bridges', np.unique([str(b[1]) for b in recv_endpoint_pairs], return_counts=True))

        return send_endpoint_pairs, recv_endpoint_pairs

    # _computer thread
    # here inputs are the endpoints we receive data from and outputs are the endpoints we send data through
    def ready(self, input_endpoints=None, output_endpoints=None):
        self.info('Readying')
        self.debug('unique send endpoints', [[str(b) for b in bl] for bl in output_endpoints.values()])
        self.debug('unique recv endpoints', [str(b) for b in input_endpoints.values()])

        self.data_storage = Multiprocessing_Data_Storage(input_endpoints, output_endpoints)

        if not self.locked.is_set():
            self.error('Forgot to lock node')
            raise Exception('Node was not locked and no inputs where set')

        self._loop = asyncio.get_event_loop()
        self._finished = self._loop.create_future()
        if len(self.input_connections) > 0:
            self.info('Registering _finished callback')
            self._bridges_closed = self._loop.create_task(self.data_storage.on_all_closed())
            self._bridges_closed.add_done_callback(self._finish)
        else:
            self.info("Node has no input connections, please make sure it calls self._finish once it's done")
        self._setup_process()

        # pre-compute required keys for _should_process
        # all keys that are non-optional or if optional, but connected
        # see _should_process for more details
        self._required_keys = [(x.key, not x.key in self.data_storage.in_bridges) for x in self.ports_in if not x.optional or self._is_input_connected(x)]

        # ports are locked from here on: cache the output port lookups used by every _emit_data call
        self._cache_out_ports()

        return self._finished

    # _computer thread
    def start(self):
        self.info('Starting')
        # TODO: not sure about this yet: seems uneccessary if we have the ready anyway..
        # -> then again this pattern might prove quite helpful in the future, ie try to connect to some sensor and disply "waiting" until all nodes are online and we can start
        #   -> prob. rather within the nodes..
        #   -> but when thinking about multiple network pcs this might make a lot of sense...
        data_storage = getattr(self, 'data_storage', None)
        if data_storage is not None and data_storage._net_out:
            # network senders connect now, not in ready(): every computer of this process is forked by now
            data_storage.start_sending()
        self._onstart()

    # TODO: currently this may be called multiple times: should we change that to ensure a single call?
    # _computer thread
    def stop(self):
        """ called to interrupt the node, ie stop processing and close all bridges """
        self.info('Stopping (interruption)')
        self.stopped = True
        try:
            self._onbeforestop()
        finally:
            # even if the hook raised: stop listening and release the bridges, or a sender in another
            # process may wait at its exit for this node to read what is left
            self._stop_bridges()
        self._onstop()

    # _computer thread
    def _stop_bridges(self):
        # if we call this _finish will still be triggered
        if self._bridges_closed and not self._bridges_closed.done():
            self._bridges_closed.cancel()

        # TODO: not sure about this here, check the documentation!
        # cancel all remaining bridge listeners (we'll not receive any further data now anymore)
        for future in self.bridge_listeners:
            future.cancel()
        self.bridge_listeners = [] # in case this gets called multiple times
        data_storage = getattr(self, 'data_storage', None)
        if data_storage is not None:
            # tell the input bridges nobody reads them anymore (lets senders in other processes exit
            # without waiting to deliver what is left)
            data_storage.stop_receiving()

        # close bridges telling the following nodes they will not receive input from us anymore
        for con in self.output_connections:
            self.debug('Closing', str(con))
        if self.output_connections:
            # closes every output bridge at once (used to be called once per connection)
            self.data_storage.close_bridges()

    # _computer thread
    def _finish(self, task=None):
        # task=none is needed for the done_callback but not used
        """ 
        called when all tasks are done, either because all of them finished or because they got cancelled, e.g by calling stop()
        """
        self.info('Finishing')
        self._onbeforefinish()

        # indicate to the node, that it now should finish wrapping up
        if not self.stopped:
            self.stop()

        # also indicate to parent, that we're finished
        # the node may have been finished before thus, we need to check the future before setting a result
        # -> if it finished and now stop() is called
        if not self._finished.done():
            self._finished.set_result(True)

        self._onfinish()


    # _computer thread
    async def _await_input(self, queue):
        net_out = self.data_storage._net_out
        while True:
            try:
                if net_out:
                    # an output goes to another host: stop taking inputs while it is congested (back-pressure)
                    await self.data_storage.wait_writable()
                ctr = await queue.update()
            except asyncio.CancelledError:
                break
            except EOFError:
                break
            except Exception as err:
                self.logger.exception(f'failed to execute _process in queue update')
                self.error(err)
                continue
            self._on_input(ctr)

    # _computer thread
    def _on_input(self, ctr):
        """Handle one entry of an input bridge: called by _await_input, or directly by bridges that push
        entries (see Bridge_local.subscribe)."""
        try:
            if ctr is None:
                # an input reached its end of stream: retry everything still waiting, since the
                # closed input no longer counts as required (see _should_process)
                for pending in self.data_storage.pending_ctrs():
                    self._process(pending)
                return
            self._process(ctr)
        except Exception as err:
            self.logger.exception(f'failed to execute _process in queue update')
            self.error(err)

    # _computer thread
    def _setup_process(self):
        self.bridge_listeners = []
        # TODO: this should not be here. Node should not now about internals of data storage (albeit, data_storage could actually be a mixin...)
        for queue in self.data_storage.in_bridges.values():
            # self.debug(str(queue))
            subscribe = getattr(queue, 'subscribe', None)
            if subscribe is not None and type(self)._await_input is Node._await_input and not self.data_storage._net_out:
                # the bridge calls _on_input itself: no task and future per message
                # (not for nodes with network outputs: they apply back-pressure in _await_input)
                self.bridge_listeners.append(subscribe(self._on_input, self._loop))
            else:
                self.bridge_listeners.append(self._loop.create_task(self._await_input(queue)))
        self.debug(f'Found {len(self.bridge_listeners)} input bridges')

        # TODO: should we add a "on fail wrap up and tell parent" task here? ie task(wait(self.bridge_listeners, return=first_exception))


    def ret(self, **kwargs):
        return kwargs

    def ret_accu_new(self, **kwargs):
        if self.ret_accumulated is None:
            def h(**inner_kwargs):
                nonlocal self
                self.ret_accumulated = None
                return self.ret(**inner_kwargs)
            self.ret_accumulated = h

        self.ret_accumulated = partial(self.ret_accumulated, **kwargs)


    # optional way to accumulate returns over multiple calls
    # will reset once ret_accumulated is called in the end
    # todo: depreacte this in favor of keeping the same interface between ret and ret_accu
    def ret_accu(self, value, port):
        if self.ret_accumulated is None:
            def h(**kwargs):
                nonlocal self
                self.ret_accumulated = None
                return self.ret(**kwargs)
            self.ret_accumulated = h
        self.ret_accumulated = partial(self.ret_accumulated, **{port.key: value})


    # === Data Stuff =================
    def _emit_data(self, data, channel: Port = None, ctr: int = None):
        """
        Called in computation process, ie self.process
        Emits data to childs, ie child.receive_data
        """
        # TODO: consider how to handle this:
        # basically: i would like every node to pass data via returns
        # however, in some producer cases (also biokit train status cases), returns are not feasible but emit must be called directly
        # not sure how to handle that...
        # parent_caller = inspect.getouterframes( inspect.currentframe() )[1]
        # if not parent_caller.filename.startswith(INSTALL_LOC):
        #     # print('parent', parent_caller.filename)
        #     self.warn('_emit_data should only be called by nodes directly if they know what they ')

        out_ports = self._out_ports
        if out_ports is None:
            # not readied yet (ports may still change until then): look them up every time
            out_ports = {p.key: p for p in self.ports_out}

        # str first: that is what ret() dicts use
        if type(channel) == str:
            # self.info(f'Call by str will be deprecated, got: {channel}', [p.key for p in self.ports_out])
            if channel not in out_ports:
                #._fields:
                raise ValueError(f'Unknown Port {str(self)}.{channel}')
        elif channel is None:
            channel = next(iter(out_ports))
        elif isinstance(channel, Port):
            channel = channel.key

        clock = self._ctr if ctr is None else ctr

        if __debug__:
            # checks if the sent data adhere to the set port type
            port = out_ports.get(channel)
            if port is None:
                port = self.get_port_out_by_key(channel)
            val_ok, msg = port.check_value(data)
            assert val_ok, f"Error: {msg}; On channel: {str(self)}.{channel}"

        if self.logger.isEnabledFor(logging.DEBUG):
            self.debug(f'Emitting data of {type(data)} over {channel} at clock: {clock} / ctr: {ctr}')
        self.data_storage.put(channel, clock, data)

    def _cache_out_ports(self):
        """Map output port key -> port (in Ports_collection order). Cached once the node is readied, as
        ports are locked from then on."""
        self._out_ports = {p.key: p for p in self.ports_out}


    def _process(self, ctr):
        """
        called in location of self
        called every time something is put into the queue / we received some data (ie if there are three inputs, we expect this to be called three times, before the clock should advance)
        """
        debug = self.logger.isEnabledFor(logging.DEBUG)
        if debug:
            self.debug('_Process triggered')
        assert (self._ctr is None) or (self._ctr <= ctr), "Ctr already processed"

        # update current state, based on own clock
        _current_data = self.data_storage.get(ctr=ctr)

        # Considered to type check here as well, but not necessary, as every data that arrives here must be the type it was sent
        # and connections should only be allowed between compatible types

        # sure?
        if self.reporters:
            self._report(current_state = {"ctr": ctr, "data": _current_data})

        # check if all required data to proceed is available and then call process
        # then cleanup aggregated data and advance our own clock
        if self._should_process(**_current_data):
            if debug:
                self.debug('[Processed]', ctr, _current_data.keys())
            self._ctr = ctr
            if not self._inline_process:
                emit_data = self._call_user_fn_process(self.process, 'process', **_current_data, _ctr=ctr)
            else:
                # same as _call_user_fn, inlined: saves a frame and a kwargs copy per message
                try:
                    emit_data = self.process(**_current_data, _ctr=ctr)
                except Exception as e:
                    self.error('failed to execute process')
                    self.error(e)
                    self.error(traceback.format_exc())
                    emit_data = None
            if emit_data is not None:
                emit_ctr = None
                if type(emit_data) == tuple:
                    emit_data, emit_ctr = emit_data
                for key, val in emit_data.items():
                    self._emit_data(data=val, channel=key, ctr=emit_ctr)
            if debug:
                self.debug('process fn finished')
            if self.reporters:
                self._report(node = self) # for latency and calc reasons
            self.data_storage.discard_before(ctr)
        elif debug:
            self.debug('[Skipped]', ctr, _current_data.keys())
        if debug:
            self.debug('_Process finished')

    # === Performance Stuff =================
    # def timeit(self):
    #     pass

    # TODO: Look at the original timing code, ideas and plots

    ## TODO: this is an absolute hack. remove! consider how to do this, maybe consider the pickle/sklearn interfaces?
    def _set_attr(self, **kwargs):
        # make sure the names are unique when being set
        if 'name' in kwargs:
            if not self.is_unique_name(kwargs['name']):
                kwargs['name'] = self.create_unique_name(kwargs['name'])

        # set values (again, we need a more specific idea of how node states and setting changes should look like!)
        for key, val in kwargs.items():
            setattr(self, key, val)

        # return the finally set values (TODO: should this be explizit? or would it be better to expect that params might not by finally set as passed?)
        return kwargs

    # === Node Specific Stuff =================
    # (Computation, Render)
    # TODO: consider changing this to follow the pickle conventions
    def _settings(self):
        return {"name": self.name}

    def _should_process(self, **kwargs):
        """
        Given the inputs, this determines if process should be called on the new data or not
        params: **ports_in
        returns bool (if process should be called with these inputs)

        Default:
        1. All non-optional inputs must be present unless their bridge is closed, they may be None
        2. Optional inputs must be present if the input port is connected, but can be omitted if the bridge is closed
        -> psudeo: (optional and connected) or not closed
        "not closed" is more expensive to calc so we hope for early termination in the first condition as those values do not change, we should pre-calc them in _on_start or similar
        -> see ready() for the pre-calculation
        """
        # Same result as `set(kwargs) >= {required keys}`, but a key that was given never needs the
        # (more expensive) closed_and_empty() check, and no sets are built per message.
        # it's okay if we get more keys than are needed
        # e.g. we might get one key, whose bridge is then closed and get the other key later
        # then the given would move from {1} to {1, 2} and the required would have moved from {1, 2} to {2} => given >= required
        for key, key_not_in_bridge in self._required_keys:
            if key in kwargs:
                continue
            # the key is required as long as the bridge is not closed and empty
            # if the key is is not present in the storage bridges, the node is wrongly connected, but the key should still be required
            if key_not_in_bridge or not self.data_storage.in_bridges[key].closed_and_empty():
                return False
        return True

    def process_time_series(self, ts):
        return ts

    # TODO: does this hold up for anything except the "standard" Data stream?
    def process(self, data, **kwargs):
        """
        Heart of the nodes processing, should be a stateless(/functional) processing function,
        ie "self" should only be used to call _emit_[data|draw].
        However, if you really require a separate state management of your own, you may use self

        TODO: consider later on if we might change this to not call _emit but just return the stuff needed...
        -> pro: clearer process functions, more likely to actually be funcitonal; cannot have confusion when emitting twice in the same channel
        -> con: children need to wait until the full node is finished with processing (ie: no ability to do partial computations (not sure if we want those, tho))

        params: **ports_in
        returns None
        """
        self.ret_accu(list(map(self.process_time_series, data)), port=self.ports_out[0])
        return self.ret_accumulated()

    def _onstart(self):
        """
        executed on start
        """
        pass

    def _onbeforestop(self):
        """
        executed on stop
        """
        pass

    def _onstop(self):
        """
        executed on stop
        """
        pass

    def _onbeforefinish(self):
        """
        executed before finishing the node, ie before _finish is called
        """
        pass

    def _onfinish(self):
        """
        executed after finishing the node, ie after _finish is called
        """
        pass