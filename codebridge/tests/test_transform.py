from codebridge.transform.rule_based import to_controller_from_jaxrs, to_controller_from_servlet_or_action

SERVLET_WITH_JDBC = """package com.acme.web;

import java.io.IOException;
import java.io.PrintWriter;
import java.sql.Connection;
import java.sql.SQLException;
import javax.servlet.ServletException;
import javax.servlet.http.HttpServlet;
import javax.servlet.http.HttpServletRequest;
import javax.servlet.http.HttpServletResponse;
import com.acme.dao.ItemDao;
import com.acme.util.DbUtil;

public class ItemServlet extends HttpServlet {

    private ItemDao dao = new ItemDao();

    protected void doGet(HttpServletRequest request, HttpServletResponse response) throws ServletException, IOException {
        String id = request.getParameter("id");
        response.setContentType("text/plain");
        PrintWriter out = response.getWriter();
        out.print(count(id));
    }

    private String count(String id) {
        Connection conn = null;
        try {
            conn = DbUtil.getConnection();
            return conn.getCatalog() + id;
        } catch (SQLException e) {
            throw new RuntimeException(e);
        } finally {
            DbUtil.close(conn);
        }
    }
}
"""

JAXRS_PUT_DELETE = """package com.acme.web;

import javax.ws.rs.DELETE;
import javax.ws.rs.PUT;
import javax.ws.rs.Path;
import javax.ws.rs.PathParam;
import javax.ws.rs.Produces;
import javax.ws.rs.QueryParam;

@Path("/item")
public class ItemResource {

    @PUT
    @Path("/{id}")
    @Produces("text/plain")
    public String update(@PathParam("id") String id, @QueryParam("name") String name) {
        return id + name;
    }

    @DELETE
    @Path("/{id}")
    @Produces("text/plain")
    public String delete(@PathParam("id") String id) {
        return id;
    }
}
"""


def test_t12_injects_datasource_into_controller():
    log = []
    name, text = to_controller_from_servlet_or_action(SERVLET_WITH_JDBC, "com.acme.web", "ItemServlet", "item",
                                                       "servlet", {"ItemServlet", "ItemDao", "DbUtil"}, log)
    assert name == "ItemController"
    assert "DbUtil.getConnection()" not in text and "dataSource.getConnection()" in text
    assert "import javax.sql.DataSource;" in text
    assert "private final DataSource dataSource;" in text
    assert "public ItemController(ItemDao dao, DataSource dataSource) {" in text
    assert "return count(id);" in text                                   # T6 on the handler
    assert any("T12" in line for line in log)


def test_t12_leaves_controllers_without_jdbc_alone():
    log = []
    src = SERVLET_WITH_JDBC.replace("DbUtil.getConnection()", "null")
    _, text = to_controller_from_servlet_or_action(src, "com.acme.web", "ItemServlet", "item", "servlet",
                                                   {"ItemServlet", "ItemDao"}, log)
    assert "DataSource" not in text and not any("T12" in line for line in log)


def test_t4_maps_put_and_delete():
    log = []
    _, text = to_controller_from_jaxrs(JAXRS_PUT_DELETE, "com.acme.web", "ItemResource", {"ItemResource"}, log)
    assert '@PutMapping(value = "/{id}", produces = "text/plain")' in text
    assert '@DeleteMapping(value = "/{id}", produces = "text/plain")' in text
    assert "import org.springframework.web.bind.annotation.PutMapping;" in text
    assert "import org.springframework.web.bind.annotation.DeleteMapping;" in text
    assert "javax.ws.rs" not in text
