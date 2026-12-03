# from modules.bag_recorder_module import IModule, AsState
from datetime import datetime
import glob
import os
import subprocess
import threading
import shlex

#-------------------
import signal

from rclpy.duration import Duration
from std_msgs.msg import String
#-------------------

from modules.imodule import AsState, IModule

class bag_recorder(IModule):
    def __init__(self, debug: bool, start_state: AsState, config: dict, node) -> None:
        super().__init__(debug, start_state, config, node)

        self.config = config
        #Crea publisher su /tul/bag_status ed evita conferme duplicate
        self._status_publisher = self._node.create_publisher(
            String, '/tul/bag_status', 10
        )
        self._status_reported = False
        #------------------------

    def _module_init(self) -> None:
        if self._debug:
            self._node.get_logger().info("[bag_recorder]: INIT")

#       ===== BAG INIT =====
        
        # init variables
        self.bag_dir = self.if_exists_return_value('bag_dir', self.config, "./bag/")
        self.bag_name = self.if_exists_return_value('bag_name', self.config, "./bag/")
        self.timestamp_format = self.if_exists_return_value('date_format', self.config, "%Y%m%d_%H%M%S")
        self.use_id = self.if_exists_return_value('enable_ids', self.config, False)
        self.qos_path = self.if_exists_return_value('qos_profile_path', self.config, "")
        self.qos_profile = "--qos-profile-overrides-path " + str(self.qos_path) if self.qos_path != None and os.path.exists(self.qos_path) else ""
        self.bag_args = self.if_exists_return_value('bag_args', self.config, "")
        self.bag_topics = self.if_exists_return_value('topics', self.config, "")

        # set state
        self.module_stop = False
        
        #Distingue unn arresto regolare da uno anomalo
        self._recorder_failed = False
        #----------------------------------

        # check if args contains illegal arguments
        if self.bag_args != None and "-o" in self.bag_args:
            self._node.get_logger().error("[bag_recorder]: illegal arg in bag_args. Specify bag output filename inside bag_name, not inside the bag_args")

        # set bag uri
        #  check if bag_dir ends with /
        if self.bag_dir[-1] != "/":
            self.bag_dir = self.bag_dir+"/"
            self._node.get_logger().warning(f"[bag_recorder]: invalid bag dir, must end with '/', saving as'{self.bag_dir}'")
        self.uri = self.bag_dir + self.bag_name
        #  check if bag_name ends with /
        if "/" in self.bag_name:
            self.bag_name = self.bag_name.split("/")[-1]
            self._node.get_logger().warning(f"[bag_recorder]: invalid bag name, '/' not permited, saving as'{self.bag_name}'")
        
        self.uri = self.bag_dir + self.bag_name
        
        #  set id
        if self.use_id:
            self.uri = self.uri + "__" + self.get_bag_id()
        
        #  set timestamp
        if "TIMESTAMP" in self.uri:
            self.timestamp = datetime.now().strftime(self.timestamp_format)
            self.uri = self.uri.replace("TIMESTAMP",self.timestamp)

        # create dirs
        os.makedirs(self.bag_dir, exist_ok=True)

        if self._debug:
            self._node.get_logger().info(f"[bag_recorder] [DEBUG]: bag uri: {self.uri}")



    def _module_start(self) -> None:
        if self._debug:
            self._node.get_logger().info("[bag_recorder]: START")

        cmd = f"ros2 bag record {self.bag_topics} {self.bag_args} {self.qos_profile} -o {self.uri}"
        args = shlex.split(cmd)
        self.process = subprocess.Popen(args, stderr=open(self.uri + '.log', 'wb'), text=True)

        if self._debug:
            self._node.get_logger().info("[bag_recorder] [DEBUG]: subprocess created")
        
        self.monitor_thread = threading.Thread(target=self.monitor_callback,daemon=True)
        self.monitor_thread.start()

    #Funzione _module_stop() modificata per attendere che il recorder termini
    def _module_stop(self) -> None:
        if self._debug:
            self._node.get_logger().info("[bag_recorder]: STOP")

        if self._status_reported:
            return
        
        #Marca il processo come errore se termina quando non dovrebbe
        if hasattr(self, "process") and self.process.poll() is not None:
            self._recorder_failed = True

        self.module_stop = True

        if not hasattr(self, "process"):
            return
        
        stop_timeout = 30

        try:
            if self.process.poll() is None:
                self.process.send_signal(signal.SIGINT)

            return_code = self.process.wait(timeout=stop_timeout)
            
            #Attende che il monitor abbia terminato il controllo
            self.monitor_thread.join()

            if self._recorder_failed:
                self._publish_status(
                    f"ERROR: recorder stopped unexpectedly (exit code {return_code})"
                )
                return

            if return_code != 0:
                self._publish_status(
                    f"ERROR: recorder exited with code {return_code}"
                )
                return

            verified, details = self._verify_bag()

            if verified:
                self._publish_status(
                    "SUCCESS: bag closed and readable"
                )
            else:
                self._publish_status(f"ERROR: {details}")

        except subprocess.TimeoutExpired:
            self._node.get_logger().error(
                f"[bag_recorder] SIGINT timeout after {stop_timeout} seconds. "
                "Attempting forced termination."
            )

            try:
                if self.process.poll() is None:
                    self.process.terminate()
                    self.process.wait(timeout=5)

            except subprocess.TimeoutExpired:
                self.process.kill()
                self.process.wait()

            self._publish_status(
                f"ERROR: recorder did not stop within {stop_timeout} seconds. "
                "Forced termination attempted."
            )
            return
        
        except Exception as e:
            self._publish_status(
                f"ERROR: shutdown or verification failed: {e}"
            )
    
    #Pubblica un messaggio di stato sul topic /tul/bag_status e nel log di ROS
    def _publish_status(self, message: str) -> None:
        if self._status_reported:
            return

        msg = String()
        msg.data = message
        self._status_publisher.publish(msg)

        self._node.get_logger().info(f"[bag_recorder] {message}")
        self._status_reported = True

    #Se metadata.yaml esiste ed è leggibile, esito positivo, altrimenti stampa l'errore 
    def _verify_bag(self) -> tuple[bool, str]:
        metadata_path = os.path.join(self.uri, "metadata.yaml")

        if not os.path.isfile(metadata_path):
            return False, "metadata.yaml missing"

        try:
            result = subprocess.run(
                ["ros2", "bag", "info", self.uri],
                capture_output=True,
                text=True,
                timeout=30
            )

            if result.returncode != 0:
                return False, f"ros2 bag info failed: {result.stderr}"

            return True, "bag closed and readable"

        except subprocess.TimeoutExpired:
            return False, "bag verification timed out"
        except Exception as e:
            return False, f"verification error: {e}"
    #--------------------------------

    def get_bag_id(self):
        found_bags = glob.glob(f"{self.bag_dir}*__*")
        max_bag_id = 0
        for bag in found_bags:
            if os.path.isdir(bag):
                try:
                    bag_id = int(bag.split("_")[-1])
                    if bag_id > max_bag_id:
                        max_bag_id = bag_id
                except (ValueError):
                    pass
        return str(max_bag_id+1)

    #Registra l'errore se il processo termina in modo anomalo
    def monitor_callback(self):
        return_code = self.process.wait()

        if not self.module_stop:
            self._recorder_failed = True
            self._node.get_logger().error(
                f"[bag_recorder] ros2 bag record stopped unexpectedly "
                f"with return code: {return_code}"
            )
    #-------------------------------

    def if_exists_return_value(self, key, config, default):
        if key in config:
            return config[key]
        else:
            self._node.get_logger().warning(f"[bag_recorder]: value for key:{key} not found, using default value:{default}")
            return default